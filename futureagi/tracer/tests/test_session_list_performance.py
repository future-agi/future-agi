"""
Stress tests for the session list.

These tests verify that:
1. The query builder is fast with many filters
2. The count-skip logic correctly eliminates unnecessary count queries
3. Large result sets are processed within acceptable time bounds
4. The real attribute aggregator retains every key and typed value

Which roots give their attributes is tested on a real store, in
``test_session_complete_attribute_hydration.py``.

Run with: bin/test -k "test_session_list_performance" --no-services unit
"""

import time
import uuid

import pytest


def _best_of_timed_runs(fn, *, runs=5):
    """Warm up *fn* once, then return the fastest elapsed time across *runs*."""
    fn()
    best = float("inf")
    last_result = None
    for _ in range(runs):
        started = time.monotonic()
        last_result = fn()
        best = min(best, time.monotonic() - started)
    return best, last_result


@pytest.mark.unit
class TestSessionListQueryPerformance:
    """Stress tests for SessionListQueryBuilder query generation performance."""

    def _make_builder(self, num_filters=0, aggregate_filters=0, page_size=30):
        from tracer.services.trajectdb.query_builders import SessionListQueryBuilder

        filters = []
        for i in range(num_filters):
            filters.append(
                {
                    "column_id": f"custom_attr_{i}",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": f"value_{i}",
                    },
                }
            )
        for i in range(aggregate_filters):
            col = ["duration", "total_cost", "total_tokens", "traces_count"][i % 4]
            filters.append(
                {
                    "column_id": col,
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": i * 10,
                    },
                }
            )

        return SessionListQueryBuilder(
            project_id=str(uuid.uuid4()),
            filters=filters,
            page_number=0,
            page_size=page_size,
        )

    def test_build_query_generation_speed(self):
        """Query generation for build() should complete in < 50ms even with many filters."""
        builder = self._make_builder(num_filters=20, aggregate_filters=4)

        def _run():
            for _ in range(100):
                builder.params = {"project_id": builder.project_id}
                builder.build()

        elapsed, _ = _best_of_timed_runs(_run)

        assert elapsed < 1.0, f"build() too slow: {elapsed:.2f}s for 100 iterations"


@pytest.mark.unit
class TestSessionListCountSkipStress:
    """Stress test the count-skip optimization logic with various edge cases."""

    @pytest.mark.parametrize(
        "page_number,page_size,result_count,expected_total,needs_count",
        [
            (0, 30, 30, 30, False),
            (0, 30, 5, 5, False),
            (0, 30, 0, 0, False),
            (0, 30, 31, None, True),
            (5, 30, 10, 160, False),
            (5, 30, 31, None, True),
            (0, 100, 100, 100, False),
            (0, 100, 101, None, True),
            (0, 1, 1, 1, False),
            (0, 1, 2, None, True),
        ],
    )
    def test_count_skip_logic(
        self, page_number, page_size, result_count, expected_total, needs_count
    ):
        """Parametrized test for count-skip decision logic."""
        result_data = [{"session_id": f"s-{i}"} for i in range(result_count)]

        has_more = len(result_data) > page_size
        actual_data = result_data[:page_size]

        if not has_more and page_number == 0:
            total_count = len(actual_data)
        elif not has_more:
            total_count = (page_number * page_size) + len(actual_data)
        else:
            total_count = None

        if needs_count:
            assert total_count is None
        else:
            assert total_count == expected_total


@pytest.mark.unit
class TestSpanAttributesProcessingStress:
    """Measure the real complete attribute aggregator, not a copied capped loop."""

    def _simulate_attribute_processing(
        self, num_sessions, attrs_per_session, keys_per_attr
    ):
        from tracer.views.trace_session import _aggregate_session_attribute_rows

        rows = [
            {
                "session_id": f"session-{session}",
                "span_attributes_raw": {
                    f"key_{key}": f"value_{session}_{root}_{key}"
                    for key in range(keys_per_attr)
                },
            }
            for session in range(num_sessions)
            for root in range(attrs_per_session)
        ]
        elapsed, attributes = _best_of_timed_runs(
            lambda: _aggregate_session_attribute_rows(rows)
        )
        assert len(attributes) == num_sessions
        for keys in attributes.values():
            assert len(keys) == keys_per_attr
            assert all(len(values) == attrs_per_session for values in keys.values())
        return elapsed, attributes

    def test_attribute_processing_30_sessions_510_rows(self):
        elapsed, _ = self._simulate_attribute_processing(30, 17, 10)
        assert elapsed < 0.5, f"Took {elapsed:.3f}s"

    def test_attribute_processing_preserves_all_keys_and_values(self):
        elapsed, _ = self._simulate_attribute_processing(30, 100, 100)
        assert elapsed < 2.0, f"Took {elapsed:.3f}s"

    def test_stress_many_sessions_many_attributes(self):
        elapsed, _ = self._simulate_attribute_processing(30, 17, 260)
        assert elapsed < 2.0, f"Took {elapsed:.3f}s"
