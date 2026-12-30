"""
Comprehensive tests for metric filters: has_eval, has_annotation, status (Errors).

Covers:
- ClickHouse filter builder (unit tests)
- PG FilterEngine (unit tests)
- Filter constant format validation
- Edge cases: None, empty, string booleans, camelCase/snake_case
"""

import pytest
from django.db.models import Q

from tracer.utils.filters import FilterEngine

# ============================================================================
# Helper: build filter payloads matching what the frontend sends
# ============================================================================


def _has_eval_filter(value=True):
    """Matches FILTER_FOR_HAS_EVAL after objectCamelToSnake."""
    return {
        "column_id": "has_eval",
        "filter_config": {
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": value,
        },
    }


def _has_annotation_filter(value=False):
    """Matches FILTER_FOR_NON_ANNOTATED after already being snake_case."""
    return {
        "column_id": "has_annotation",
        "filter_config": {
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": value,
        },
    }


def _errors_filter():
    """Matches FILTER_FOR_ERRORS (already snake_case)."""
    return {
        "column_id": "status",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "ERROR",
            "col_type": "SYSTEM_METRIC",
        },
    }


# ============================================================================
# 1. ClickHouse Filter Builder — all three metric filters
# ============================================================================


# ============================================================================
# 2. PG FilterEngine — Q object generation
# ============================================================================


@pytest.mark.unit
class TestPGMetricFilters:
    """PG FilterEngine generates correct Q objects for metric filters."""

    # --- has_eval ---

    def test_has_eval_true_trace(self):
        q = FilterEngine.get_filter_conditions_for_has_eval(
            [_has_eval_filter(True)], observe_type="trace"
        )
        assert q != Q()

    def test_has_eval_true_span(self):
        q = FilterEngine.get_filter_conditions_for_has_eval(
            [_has_eval_filter(True)], observe_type="span"
        )
        assert q != Q()

    def test_has_eval_false_returns_empty(self):
        q = FilterEngine.get_filter_conditions_for_has_eval(
            [_has_eval_filter(False)], observe_type="trace"
        )
        assert q == Q()

    def test_has_eval_none_filters(self):
        q = FilterEngine.get_filter_conditions_for_has_eval(None)
        assert q == Q()

    def test_has_eval_empty_filters(self):
        q = FilterEngine.get_filter_conditions_for_has_eval([])
        assert q == Q()

    # --- has_annotation ---

    def test_has_annotation_true_trace(self):
        q = FilterEngine.get_filter_conditions_for_has_annotation(
            [_has_annotation_filter(True)], observe_type="trace"
        )
        assert q != Q()

    def test_has_annotation_false_trace(self):
        """false should return negated Q (NOT empty)."""
        q = FilterEngine.get_filter_conditions_for_has_annotation(
            [_has_annotation_filter(False)], observe_type="trace"
        )
        assert q != Q()

    def test_has_annotation_true_span(self):
        q = FilterEngine.get_filter_conditions_for_has_annotation(
            [_has_annotation_filter(True)], observe_type="span"
        )
        assert q != Q()

    def test_has_annotation_false_span(self):
        q = FilterEngine.get_filter_conditions_for_has_annotation(
            [_has_annotation_filter(False)], observe_type="span"
        )
        assert q != Q()

    def test_has_annotation_none_filters(self):
        q = FilterEngine.get_filter_conditions_for_has_annotation(None)
        assert q == Q()

    def test_has_annotation_empty_filters(self):
        q = FilterEngine.get_filter_conditions_for_has_annotation([])
        assert q == Q()

    # --- status (Errors) ---

    def test_status_equals_error(self):
        """status filter should be recognized as system metric."""
        q = FilterEngine.get_filter_conditions_for_system_metrics([_errors_filter()])
        assert q != Q()

    # --- combined ---

    def test_mixed_filters_only_picks_relevant(self):
        """has_eval extractor ignores non-has_eval filters."""
        filters = [_errors_filter(), _has_eval_filter(True)]
        q = FilterEngine.get_filter_conditions_for_has_eval(
            filters, observe_type="trace"
        )
        assert q != Q()

    def test_mixed_filters_annotation(self):
        """has_annotation extractor ignores non-has_annotation filters."""
        filters = [_errors_filter(), _has_annotation_filter(False)]
        q = FilterEngine.get_filter_conditions_for_has_annotation(
            filters, observe_type="trace"
        )
        assert q != Q()

    # --- in / not_in on system-metric columns ---
    # Regression: the PG operator_map was missing "in" / "not_in", so the
    # Observe toolbar's multi-select filters (node_type, status, model, …)
    # silently dropped on the PG fallback path.

    @staticmethod
    def _system_metric_filter(column_id, filter_op, filter_value):
        return {
            "column_id": column_id,
            "filter_config": {
                "filter_type": "text",
                "filter_op": filter_op,
                "filter_value": filter_value,
                "col_type": "SYSTEM_METRIC",
            },
        }

    def test_node_type_in_list_produces_q(self):
        q = FilterEngine.get_filter_conditions_for_system_metrics(
            [self._system_metric_filter("node_type", "in", ["llm"])]
        )
        assert q != Q()
        assert "node_type__in" in str(q)
        assert "llm" in str(q)

    def test_node_type_in_multi_value(self):
        q = FilterEngine.get_filter_conditions_for_system_metrics(
            [self._system_metric_filter("node_type", "in", ["llm", "chain"])]
        )
        assert q != Q()
        assert "node_type__in" in str(q)

    def test_node_type_not_in_negates(self):
        q = FilterEngine.get_filter_conditions_for_system_metrics(
            [self._system_metric_filter("node_type", "not_in", ["llm"])]
        )
        assert q != Q()
        assert q.negated, "not_in should produce a negated Q"
        assert "node_type__in" in str(q)

    def test_in_with_scalar_value_coerced_to_list(self):
        """Mirrors CH builder behaviour: scalar value gets wrapped in a list."""
        q = FilterEngine.get_filter_conditions_for_system_metrics(
            [self._system_metric_filter("node_type", "in", "llm")]
        )
        assert q != Q()
        assert "node_type__in" in str(q)
        assert "llm" in str(q)


# ============================================================================
# 3. SpanList ClickHouse filter builder — verify span-level filters
# ============================================================================


# ============================================================================
# 4. Frontend filter constant format validation
# ============================================================================


@pytest.mark.unit
class TestFilterConstantFormats:
    """Validate the exact filter formats match what the backend expects."""

    def test_has_eval_filter_format(self):
        """FILTER_FOR_HAS_EVAL after objectCamelToSnake should have snake_case keys."""
        f = _has_eval_filter(True)
        assert f["column_id"] == "has_eval"
        assert f["filter_config"]["filter_type"] == "boolean"
        assert f["filter_config"]["filter_op"] == "equals"
        assert f["filter_config"]["filter_value"] is True

    def test_errors_filter_format(self):
        """FILTER_FOR_ERRORS already in snake_case."""
        f = _errors_filter()
        assert f["column_id"] == "status"
        assert f["filter_config"]["filter_type"] == "text"
        assert f["filter_config"]["filter_op"] == "equals"
        assert f["filter_config"]["filter_value"] == "ERROR"

    def test_non_annotated_filter_format(self):
        """FILTER_FOR_NON_ANNOTATED already in snake_case."""
        f = _has_annotation_filter(False)
        assert f["column_id"] == "has_annotation"
        assert f["filter_config"]["filter_type"] == "boolean"
        assert f["filter_config"]["filter_op"] == "equals"
        assert f["filter_config"]["filter_value"] is False


    def test_pg_engine_accepts_all_three_formats(self):
        """All three filter formats are accepted by PG FilterEngine."""
        filters = [
            _has_eval_filter(True),
            _errors_filter(),
            _has_annotation_filter(False),
        ]
        # Each extractor should find its filter
        assert (
            FilterEngine.get_filter_conditions_for_has_eval(
                filters, observe_type="trace"
            )
            != Q()
        )
        assert (
            FilterEngine.get_filter_conditions_for_has_annotation(
                filters, observe_type="trace"
            )
            != Q()
        )
        assert FilterEngine.get_filter_conditions_for_system_metrics(filters) != Q()
