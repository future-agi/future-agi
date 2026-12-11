"""Regression tests for monitor update row locking and GraphDataConsumer frame authz."""

import inspect
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from tracer.services.clickhouse.query_builders.base import _utc_isoformat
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


@pytest.mark.unit
def test_utc_isoformat_handles_naive_and_aware_timestamps():
    naive = datetime(2026, 6, 1, 12, 30, 0)
    aware = datetime(2026, 6, 1, 12, 30, 0, tzinfo=UTC)
    assert _utc_isoformat(naive) == "2026-06-01T12:30:00+00:00"
    assert _utc_isoformat(aware) == "2026-06-01T12:30:00+00:00"
