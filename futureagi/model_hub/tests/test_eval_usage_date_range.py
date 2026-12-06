"""An explicit Usage date range is half-open: [start_date, end_date).

The date picker ends a one-day pick at the next day's midnight. That midnight
belongs to the next day, so a run created exactly then is not counted, and the
chart has no bucket for it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace

import pytest

from ee.usage.models.usage import APICallLog, APICallStatusChoices
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.selectors.eval_usage import (
    EvalUsageChartBucket,
    EvalUsageRead,
    EvalUsageReadCompleteness,
)
from model_hub.serializers.contracts import EvalUsageQuerySerializer
from model_hub.views import separate_evals

DAY = datetime(2026, 8, 12, tzinfo=UTC)
NEXT_DAY = DAY + timedelta(days=1)


def _template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name=f"usage-date-range-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail", "eval_type_id": "AgentEvaluator"},
        eval_tags=["llm"],
        criteria="Check {{response}}",
        model="turing_large",
        visible_ui=True,
    )


def _run_at(template, organization, workspace, created_at):
    row = APICallLog.objects.create(
        organization=organization,
        workspace=workspace,
        status=APICallStatusChoices.SUCCESS.value,
        cost=0.01,
        deducted_cost=0,
        source="eval_playground",
        source_id=str(template.id),
        config={"output": {"output": "Passed"}},
    )
    APICallLog.objects.filter(id=row.id).update(created_at=created_at)
    return row


@pytest.mark.django_db
def test_one_day_custom_range_counts_exactly_that_day(
    auth_client, organization, workspace, settings
):
    settings.EVAL_USAGE_CLICKHOUSE_ENABLED = False
    template = _template(organization, workspace)
    first = _run_at(template, organization, workspace, DAY)
    midday = _run_at(template, organization, workspace, DAY + timedelta(hours=12))
    _run_at(template, organization, workspace, NEXT_DAY)
    _run_at(template, organization, workspace, DAY - timedelta(seconds=1))

    response = auth_client.get(
        f"/model-hub/eval-templates/{template.id}/usage/",
        {
            "page": 0,
            "page_size": 25,
            "period": "1d",
            "start_date": DAY.isoformat(),
            "end_date": NEXT_DAY.isoformat(),
        },
    )

    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["stats"]["total_runs"] == 4
    assert result["stats"]["runs_period"] == 2
    assert result["logs"]["total"] == 2
    assert {row["row_id"] for row in result["table"]} == {
        str(first.log_id),
        str(midday.log_id),
    }
    # 1d reads use 6-hour buckets: four for the day, none at the next midnight.
    timestamps = [
        datetime.fromisoformat(point["timestamp"]) for point in result["chart"]
    ]
    assert timestamps == [DAY + timedelta(hours=6 * index) for index in range(4)]
    assert sum(point["calls"] for point in result["chart"]) == 2


@pytest.mark.django_db
def test_clickhouse_one_day_custom_range_has_no_next_midnight_bucket(
    organization, workspace, settings, monkeypatch
):
    settings.EVAL_USAGE_CLICKHOUSE_ENABLED = True
    template = _template(organization, workspace)
    monkeypatch.setattr(separate_evals, "APICallLog", SimpleNamespace())
    monkeypatch.setattr(separate_evals, "is_clickhouse_enabled", lambda: True)
    received = {}

    def read(**kwargs):
        received.update(kwargs)
        return EvalUsageRead(
            total_runs=2,
            runs_period=2,
            chart=[
                EvalUsageChartBucket(
                    bucket=bucket,
                    calls=1,
                    avg_duration=None,
                    avg_score=None,
                    pass_count=1,
                    fail_count=0,
                )
                for bucket in (DAY, DAY + timedelta(hours=12))
            ],
            logs=[],
            completeness=EvalUsageReadCompleteness.COMPLETE,
            unavailable_fields=(),
        )

    monkeypatch.setattr(separate_evals, "read_eval_usage", read)
    query = EvalUsageQuerySerializer(
        data={
            "page": 0,
            "page_size": 25,
            "period": "1d",
            "start_date": DAY.isoformat(),
            "end_date": NEXT_DAY.isoformat(),
        }
    )
    query.is_valid(raise_exception=True)
    # The snapshot worker runs the read inline; a public request would only
    # schedule it.
    request = SimpleNamespace(
        validated_query_data=query.validated_data,
        organization=organization,
        workspace=workspace,
        user=SimpleNamespace(organization=organization),
        _exact_aggregation_worker=True,
    )

    response = unwrap(separate_evals.EvalUsageStatsView.get)(
        separate_evals.EvalUsageStatsView(), request, template.id
    )

    assert response.status_code == 200, response.data
    assert received["end_date"] == NEXT_DAY
    timestamps = [
        datetime.fromisoformat(point["timestamp"])
        for point in response.data["result"]["chart"]
    ]
    assert timestamps == [DAY + timedelta(hours=6 * index) for index in range(4)]
    assert sum(point["calls"] for point in response.data["result"]["chart"]) == 2
