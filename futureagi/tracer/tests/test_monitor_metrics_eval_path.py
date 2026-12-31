"""Which eval results a monitor's EVALUATION_METRICS counts: the completed ones
of the project's spans, and of its sessions, that were active in the window."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    MonitorMetricsQueryBuilder,
)
from tracer.tests._tdb_seed import seed_spans

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
EVAL_CONFIG_ID = "22222222-2222-2222-2222-222222222222"
START = datetime(2026, 8, 1, tzinfo=UTC)
END = datetime(2026, 8, 8, tzinfo=UTC)
HOUR = timedelta(hours=1)

ATTR_FILTER = {
    "span_attributes_filters": [
        {
            "column_id": "my.attr",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "x",
            },
        }
    ]
}


def _builder(
    cls: type[MonitorMetricsQueryBuilder] = MonitorMetricsQueryBuilder,
    output_type: str = "SCORE",
    filters=None,
) -> MonitorMetricsQueryBuilder:
    return cls(
        project_id=PROJECT_ID,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type=output_type,
        filters=filters,
    )


class _Evals:
    """One project's spans and the results of one eval, on the test server."""

    def __init__(self) -> None:
        self.project, self.config = str(uuid4()), str(uuid4())
        self.client = get_trajectdb_client()

    def span(self, *, at=START + HOUR, session=None, project=None) -> str:
        span_id = uuid4().hex[:16]
        seed_spans(
            [
                {
                    "id": span_id,
                    "project_id": project or self.project,
                    "trace_id": str(uuid4()),
                    "trace_session_id": session,
                    "observation_type": "llm",
                    "start_time": at,
                    "end_time": at,
                }
            ]
        )
        return span_id

    def result(self, score, *, span=None, session=None, at=START + HOUR, **fields):
        self.client.insert_rows(
            "pg_tracer_eval_logger",
            [
                {
                    "id": str(uuid4()),
                    "_peerdb_version": 1,
                    "custom_eval_config_id": self.config,
                    "observation_span_id": span,
                    "trace_session_id": session,
                    "target_type": "session" if session else "span",
                    "output_float": score,
                    "status": "completed",
                    "error": False,
                    "deleted": False,
                    "created_at": at.isoformat(),
                    "updated_at": at.isoformat(),
                    **fields,
                }
            ],
        )

    def _rows(self, method, *extra):
        builder = MonitorMetricsQueryBuilder(
            project_id=self.project,
            eval_config_id=self.config,
            eval_output_type="SCORE",
        )
        metric = MonitorMetricTypeChoices.EVALUATION_METRICS
        sql, params = getattr(builder, method)(metric, START, END, *extra)
        return self.client.query(sql, params).as_dicts()

    def mean(self):
        """The metric's value, which the historical mean and the one bucket of
        the series must repeat."""
        ((value,),) = [row.values() for row in self._rows("build_metric_value_query")]
        (stats,) = self._rows("build_historical_stats_query")
        week = int((END - START).total_seconds())
        series = self._rows("build_time_series_query", week * 100)
        assert stats["mean"] == value
        assert [row["value"] for row in series] == [value]
        return value


@pytest.mark.integration
def test_a_session_result_counts_once_for_a_session_active_in_the_window() -> None:
    evals = _Evals()
    active, quiet, foreign = (str(uuid4()) for _ in range(3))
    # Two spans of the active session: its one result still counts once.
    evals.result(1.0, span=evals.span(session=active))
    evals.span(session=active)
    evals.result(4.0, session=active)
    evals.span(session=quiet, at=END + HOUR)
    evals.result(100.0, session=quiet)
    evals.span(session=foreign, project=str(uuid4()))
    evals.result(100.0, session=foreign)
    assert evals.mean() == 2.5


@pytest.mark.integration
def test_a_result_counts_by_its_spans_time_and_not_its_own() -> None:
    # "Quality of recent activity", not "evals computed recently": a result
    # computed long after its span still counts, one of an older span does not.
    evals = _Evals()
    evals.result(1.0, span=evals.span(), at=END + timedelta(days=3))
    evals.result(3.0, span=evals.span())
    evals.result(100.0, span=evals.span(at=START - HOUR))
    evals.result(100.0, span=evals.span(at=END))
    evals.result(100.0, span=evals.span(project=str(uuid4())))
    assert evals.mean() == 2.0


@pytest.mark.integration
def test_eval_rows_exclude_non_completed_statuses() -> None:
    # Queued work must not depress the rate, and a result the app deleted or
    # that failed says nothing. A row with no status is a completed one.
    evals = _Evals()
    evals.result(1.0, span=evals.span())
    evals.result(3.0, span=evals.span(), status=None)
    for status in ("pending", "running", "skipped", "errored"):
        evals.result(100.0, span=evals.span(), status=status)
    evals.result(100.0, span=evals.span(), error=True)
    evals.result(100.0, span=evals.span(), output_str="ERROR")
    evals.result(100.0, span=evals.span(), deleted=True)
    assert evals.mean() == 2.0


@pytest.mark.parametrize("output_type", ["SCORE", "PASS_FAIL", "CHOICES"])
def test_all_eval_output_types_build(output_type: str) -> None:
    b = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type=output_type,
        threshold_metric_value="Passed" if output_type != "SCORE" else None,
    )
    sql, _ = b.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    assert "FROM " in sql and "custom_eval_config_id" in sql


def test_choices_without_threshold_value_returns_null() -> None:
    # A CHOICES monitor with no selected choice can't compute anything — all
    # three query families must return the NULL/no-data shape, not broken SQL.
    b = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type="CHOICES",
        threshold_metric_value=None,
    )
    value_sql, _ = b.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    stats_sql, _ = b.build_historical_stats_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    ts_sql, _ = b.build_time_series_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END, 3600
    )
    assert "NULL" in value_sql and "output_str_list" not in value_sql
    assert "NULL" in stats_sql and "output_str_list" not in stats_sql
    assert "output_str_list" not in ts_sql


