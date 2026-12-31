"""Regression tests for monitor update row locking and GraphDataConsumer frame authz."""

import inspect
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from tracer.socket import GraphDataConsumer
from tracer.views.monitor import UserAlertMonitorView


@pytest.mark.unit
def test_update_monitor_locks_row_inside_transaction_atomic():
    source = inspect.getsource(UserAlertMonitorView._update_monitor)
    assert "transaction.atomic()" in source
    assert "select_for_update()" in source

    view = UserAlertMonitorView()
    instance = MagicMock(
        pk=uuid4(), organization_id=uuid4(), workspace_id=None, created_by_id=None
    )
    locked_instance = MagicMock(
        pk=instance.pk,
        name="Latency Monitor",
        organization_id=instance.organization_id,
        workspace_id=None,
        created_by_id=None,
        logs=[],
    )
    serializer = MagicMock()
    serializer.is_valid.return_value = True
    serializer.save.return_value = locked_instance
    serializer.data = {"id": str(instance.pk), "name": "Latency Monitor"}

    select_qs = MagicMock()
    select_qs.get.return_value = locked_instance

    request = MagicMock()
    request.data = {"name": "Latency Monitor"}

    with (
        patch("tracer.views.monitor.transaction.atomic") as mock_atomic,
        patch.object(view, "get_object", return_value=instance),
        patch(
            "tracer.views.monitor.UserAlertMonitor.no_workspace_objects.select_for_update",
            return_value=select_qs,
        ) as mock_sfu,
        patch.object(view, "get_serializer", return_value=serializer),
    ):
        resp = view._update_monitor(request, partial=True)

    assert resp.status_code == 200
    mock_atomic.assert_called_once()
    mock_sfu.assert_called_once()
    select_qs.get.assert_called_once_with(pk=instance.pk)
    locked_instance.save.assert_called_once_with(update_fields=["logs"])


@pytest.mark.unit
@pytest.mark.asyncio
async def test_socket_receive_json_uses_requested_eval_ids_and_single_authorize_frame():
    source = inspect.getsource(GraphDataConsumer.receive_json)
    assert "_requested_eval_ids" in source
    assert "_authorize_frame(eval_ids)" in source
    assert "_authorize_frame()" not in source

    consumer = GraphDataConsumer()
    consumer.scope = {}
    consumer.user = MagicMock()
    consumer.organization_id = uuid4()
    consumer.close = AsyncMock()
    consumer.send_metrics_data = AsyncMock()

    project_id = str(uuid4())
    eval_id = str(uuid4())
    assert consumer._requested_eval_ids({"evalIds": [eval_id, ""]}) == [eval_id]

    # Invalid eval UUID must refuse frame with 4003
    await consumer.receive_json({"projectId": project_id, "evalIds": ["not-a-uuid"]})
    consumer.close.assert_awaited_once_with(code=4003)
    consumer.send_metrics_data.assert_not_awaited()

    # Cross-project eval ID must refuse frame with 4003
    consumer.close.reset_mock()
    project = MagicMock(id=uuid4())
    consumer._member_project = AsyncMock(return_value=project)
    consumer._project_evals = AsyncMock(return_value=False)

    await consumer.receive_json({"projectId": project_id, "evalIds": [eval_id]})
    consumer.close.assert_awaited_once_with(code=4003)
    consumer.send_metrics_data.assert_not_awaited()


@pytest.mark.django_db
def test_pass_fail_empty_buckets_return_none_instead_of_zero(
    project, custom_eval_config
):
    """OME-1565: empty PASS_FAIL buckets must return None/null (never 0), while
    real 0.0% pass rates remain 0.0."""
    from tracer.models.observation_span import EvalLogger
    from tracer.services.trajectdb.graph_dispatch import fetch_eval_graph_ch
    from tracer.services.trajectdb.query_service import TrajectDbQueryService
    from tracer.tests._tdb_seed import seed_eval_loggers, seed_spans

    template = custom_eval_config.eval_template
    template.config = {**template.config, "output": "Pass/Fail"}
    template.save(update_fields=["config"])
    start = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)
    window = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                start.isoformat(),
                (start + timedelta(hours=3, minutes=59)).isoformat(),
            ],
        },
    }

    def values():
        graph = fetch_eval_graph_ch(
            analytics=TrajectDbQueryService(),
            project_id=str(project.id),
            filters=[window],
            interval="hour",
            req_data_config={
                "id": str(custom_eval_config.id),
                "type": "EVAL",
                "output_type": "PASS_FAIL",
            },
        )
        return [point["value"] for point in graph["data"]]

    # 1) Nothing evaluated -> all buckets are None (not 0)
    assert values() == [None, None, None, None]

    # 2) 12:00 = three of four passed, 14:00 = 0.0 (real fail), the others empty
    results = [(0, True), (0, True), (0, True), (0, False), (2, False)]
    traces = [str(uuid4()) for _ in results]
    seed_spans(
        {
            "project_id": str(project.id),
            "trace_id": trace,
            "id": f"{trace}-root",
            "name": "root",
            "observation_type": "llm",
            "status": "OK",
            "start_time": start + timedelta(hours=hour, minutes=5),
            "end_time": start + timedelta(hours=hour, minutes=5),
        }
        for trace, (hour, _) in zip(traces, results, strict=True)
    )
    seed_eval_loggers(
        EvalLogger(
            trace_id=trace,
            observation_span_id=f"{trace}-root",
            custom_eval_config_id=custom_eval_config.id,
            output_bool=passed,
            created_at=start + timedelta(hours=hour, minutes=6),
        )
        for trace, (hour, passed) in zip(traces, results, strict=True)
    )
    assert values() == [75.0, None, 0.0, None]
