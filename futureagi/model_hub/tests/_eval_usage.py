"""Read an eval template's Usage tab the way production computes it.

A public request only serves or schedules a snapshot. The snapshot worker reads
TrajectDB's mirror of the usage ledger, so a test stores its ledger rows there
and asks as the worker.
"""

from __future__ import annotations

from inspect import unwrap
from types import SimpleNamespace
from typing import Any

from ee.usage.models.usage import APICallLog
from model_hub.serializers.contracts import EvalUsageQuerySerializer
from model_hub.views import separate_evals
from tracer.tests._tdb_seed import seed_api_call_logs


def mirror_usage_runs(template: Any) -> None:
    """Store the template's ledger rows in TrajectDB, as the mirror does."""
    seed_api_call_logs(APICallLog.objects.filter(source_id=str(template.id)))


def usage_as_the_worker(
    template: Any, organization: Any, workspace: Any, query: dict[str, Any]
) -> dict[str, Any]:
    """The payload the snapshot worker computes and publishes for ``query``."""
    serializer = EvalUsageQuerySerializer(data=query)
    serializer.is_valid(raise_exception=True)
    request = SimpleNamespace(
        validated_query_data=serializer.validated_data,
        organization=organization,
        workspace=workspace,
        user=SimpleNamespace(organization=organization),
        _exact_aggregation_worker=True,
    )
    response = unwrap(separate_evals.EvalUsageStatsView.get)(
        separate_evals.EvalUsageStatsView(), request, template.id
    )
    assert response.status_code == 200, response.data
    return response.data["result"]
