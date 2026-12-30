"""Run insights read scalar metrics only, in batches."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tracer.tests.trajectory_consumer_support import FakeReader


@pytest.mark.django_db
def test_run_insights_of_a_large_run_are_read_in_batches(
    auth_client, project_version, monkeypatch
):
    from tracer.models.trace import Trace
    from tracer.views import project_version as project_version_views

    ids = [
        str(
            Trace.objects.create(
                project=project_version.project,
                project_version=project_version,
                name=f"run trace {index}",
                input={},
                output={},
            ).id
        )
        for index in range(7)
    ]
    slow, costly = ids[0], ids[-1]
    batches = []

    class _Reader(FakeReader):
        def scalar_metrics_by_trace_ids(self, trace_ids, *, project_id):
            assert project_id == str(project_version.project_id)
            batches.append(list(trace_ids))
            return [
                SimpleNamespace(
                    id=f"root-{trace_id}",
                    trace_id=trace_id,
                    parent_span_id="",
                    latency_ms=1000 if trace_id == slow else 100,
                    cost=5.0 if trace_id == costly else 0.5,
                    total_tokens=10,
                )
                for trace_id in trace_ids
            ]

    monkeypatch.setattr(project_version_views, "_INSIGHTS_TRACE_BATCH_SIZE", 3)
    monkeypatch.setattr(project_version_views, "get_reader", lambda: _Reader())
    monkeypatch.setattr(
        project_version_views.SQL_query_handler,
        "evals_insight_query",
        lambda _project_version_id: [],
    )

    response = auth_client.get(
        "/tracer/project-version/get_run_insights/",
        {"project_version_id": str(project_version.id)},
    )

    assert response.status_code == 200, response.data
    assert [len(batch) for batch in batches] == [3, 3, 1]
    assert sorted(trace_id for batch in batches for trace_id in batch) == sorted(ids)
    # The averages and outliers are those of the whole run, not of a batch.
    result = response.data.get("result", response.data)
    assert result["system_metrics"]["avg_latency_ms"] == pytest.approx(1600 / 7)
    assert result["system_metrics"]["avg_cost"] == pytest.approx(8 / 7, abs=1e-6)
    assert result["system_metrics"]["avg_tokens"] == 10
    assert result["eval_metrics"]["failed_latency"]["failed_trace_ids"] == [slow]
    assert result["eval_metrics"]["failed_cost"]["failed_trace_ids"] == [costly]
