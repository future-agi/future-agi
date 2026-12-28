"""Unit tests for span recalculate billing refusal, retrieve_loading 404, and org-level KB saves."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentcc.services import auth_bridge
from agentcc.services.gateway_client import GatewayClientError
from model_hub.tasks import develop_dataset as dataset_tasks
from tfc.middleware.workspace_context import workspace_context
from tfc.utils.signals import ensure_workspace_after_save
from tracer.models.observation_span import EvalEntryStatus, ObservationSpan
from tracer.services.eval_tasks.recalculate import RESTORED
from tracer.services.eval_tasks.run_entry import USAGE_LIMIT_SKIP
from tracer.views import observation_span as obs_views


def _eval_logger_reading(skipped_reason: str | None) -> MagicMock:
    """Fake EvalLogger for the primary-database skipped_reason read."""
    eval_logger_cls = MagicMock()
    qs = eval_logger_cls.objects.using.return_value
    qs.filter.return_value.values_list.return_value.first.return_value = skipped_reason
    return eval_logger_cls


def test_recompute_task_result_surfaces_usage_limit_refusal_reason() -> None:
    previous = SimpleNamespace(pk=uuid.uuid4(), eval_task_id=uuid.uuid4())
    entry = SimpleNamespace(
        pk=uuid.uuid4(),
        skipped_reason=f"{USAGE_LIMIT_SKIP}: PLAN_LIMIT: Monthly evaluation quota reached",
    )

    with (
        patch(
            "tracer.services.eval_tasks.run_entry.run_entry",
            return_value=EvalEntryStatus.SKIPPED,
        ),
        patch.object(obs_views, "abandon_recalculation", return_value=RESTORED),
        patch.object(
            obs_views, "EvalLogger", _eval_logger_reading(entry.skipped_reason)
        ),
    ):
        with pytest.raises(obs_views._RecalculateLeftNoResult) as exc_info:
            obs_views._recompute_task_result(previous, entry, feedback_id=None)

    assert exc_info.value.outcome == RESTORED
    assert exc_info.value.message == "Monthly evaluation quota reached"


@pytest.mark.parametrize(
    ("run_status", "skipped_reason"),
    [
        (EvalEntryStatus.SKIPPED, "missing_required_input"),
        (EvalEntryStatus.ERRORED, None),
    ],
)
def test_recompute_task_result_keeps_generic_message_for_non_usage_failures(
    run_status: str, skipped_reason: str | None
) -> None:
    previous = SimpleNamespace(pk=uuid.uuid4(), eval_task_id=uuid.uuid4())
    entry = SimpleNamespace(pk=uuid.uuid4(), skipped_reason=skipped_reason)

    with (
        patch(
            "tracer.services.eval_tasks.run_entry.run_entry",
            return_value=run_status,
        ),
        patch.object(obs_views, "abandon_recalculation", return_value=RESTORED),
        patch.object(obs_views, "EvalLogger", _eval_logger_reading(skipped_reason)),
    ):
        with pytest.raises(obs_views._RecalculateLeftNoResult) as exc_info:
            obs_views._recompute_task_result(previous, entry, feedback_id=None)

    assert exc_info.value.outcome == RESTORED
    assert exc_info.value.message == obs_views._LEFT_NO_RESULT_MESSAGES[RESTORED]

    retired_exc = obs_views._RecalculateLeftNoResult(
        obs_views.LEFT_RETIRED, detail="Monthly evaluation quota exhausted."
    )
    assert (
        obs_views._LEFT_NO_RESULT_MESSAGES[obs_views.LEFT_RETIRED]
        in retired_exc.message
    )
    assert "Monthly evaluation quota exhausted." in retired_exc.message


def test_retrieve_loading_returns_404_and_warns_without_exception_on_missing_span() -> (
    None
):
    view = obs_views.ObservationSpanView()
    request = SimpleNamespace(
        query_params={"observation_span_id": str(uuid.uuid4())},
        user=SimpleNamespace(id=uuid.uuid4()),
    )
    fake_span_cls = SimpleNamespace(
        DoesNotExist=ObservationSpan.DoesNotExist,
        objects=SimpleNamespace(
            get=MagicMock(side_effect=ObservationSpan.DoesNotExist("missing"))
        ),
    )

    with (
        patch.object(obs_views, "ObservationSpan", fake_span_cls),
        patch.object(
            obs_views, "_project_workspace_scope_q", return_value=obs_views.Q()
        ),
        patch.object(
            obs_views, "_get_request_organization", return_value=SimpleNamespace(id=1)
        ),
        patch.object(obs_views.logger, "warning") as mock_warn,
        patch.object(obs_views.logger, "exception") as mock_exc,
    ):
        response = view.retrieve_loading(request)

    assert response.status_code == 404
    assert response.data["message"] == obs_views.get_error_message(
        "OBSERVATION_SPAN_NOT_FOUND"
    )
    mock_warn.assert_called_once()
    mock_exc.assert_not_called()


def test_retrieve_loading_keeps_400_when_observation_span_id_is_missing() -> None:
    view = obs_views.ObservationSpanView()
    request = SimpleNamespace(query_params={})

    response = view.retrieve_loading(request)

    assert response.status_code == 400
    assert response.data["message"] == "observation_span_id is required"


def test_kb_task_status_saves_pass_update_fields_preserving_null_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The activity wrapper recycles DB connections; after a DB test in the same
    # worker that would touch the blocked test connection.
    monkeypatch.setattr(
        "tfc.temporal.drop_in.decorator.close_old_connections", lambda: None
    )
    saved_calls: list[dict] = []

    class _FakeKB:
        def __init__(self) -> None:
            self.pk = uuid.uuid4()
            self.id = self.pk
            self.organization_id = uuid.uuid4()
            self.workspace_id = None
            self.workspace = None
            self.status = "pending"
            self.last_error = None

        def refresh_from_db(self) -> None:
            return None

        def save(self, *args, **kwargs) -> None:
            saved_calls.append(kwargs)
            ensure_workspace_after_save(
                sender=_FakeKB, instance=self, created=False, **kwargs
            )

    kb = _FakeKB()
    fake_kb_cls = SimpleNamespace(
        all_objects=SimpleNamespace(get=MagicMock(return_value=kb)),
        objects=SimpleNamespace(get=MagicMock(return_value=kb)),
    )
    bound_ws = SimpleNamespace(id=uuid.uuid4(), organization_id=kb.organization_id)
    bound_org = SimpleNamespace(id=kb.organization_id)

    with (
        workspace_context(bound_ws, bound_org, None),
        patch.object(dataset_tasks, "KnowledgeBaseFile", fake_kb_cls),
        patch.object(dataset_tasks, "is_kb_deleted_or_cancelled", return_value=False),
        patch.object(
            dataset_tasks,
            "Row",
            SimpleNamespace(
                objects=SimpleNamespace(
                    filter=MagicMock(
                        return_value=SimpleNamespace(
                            order_by=MagicMock(
                                return_value=SimpleNamespace(
                                    values_list=MagicMock(return_value=[])
                                )
                            )
                        )
                    )
                )
            ),
        ),
        patch.object(dataset_tasks, "KBIndexer", MagicMock()),
    ):
        dataset_tasks.ingest_dataset_rows_to_kb(
            dataset_id=uuid.uuid4(),
            column_ids=["col-1"],
            kb_id=kb.id,
            org=kb.organization_id,
        )

    assert len(saved_calls) == 2
    assert saved_calls[0].get("update_fields") == ["status", "updated_at"]
    assert saved_calls[1].get("update_fields") == ["status", "last_error", "updated_at"]
    assert kb.workspace is None
    assert kb.workspace_id is None


def test_restore_missing_keys_skips_keys_deleted_mid_sync() -> None:
    live_pk = uuid.uuid4()
    deleted_mid_sync_pk = uuid.uuid4()
    live_key = SimpleNamespace(pk=live_pk, gateway_key_id="gw-live")
    deleted_key = SimpleNamespace(pk=deleted_mid_sync_pk, gateway_key_id="gw-deleted")

    first_qs = MagicMock()
    first_qs.exclude.return_value = [live_key, deleted_key]
    recheck_qs = MagicMock()
    recheck_qs.filter.return_value.values_list.return_value = [live_pk]
    unrecoverable_qs = MagicMock()
    unrecoverable_qs.filter.return_value.exclude.return_value.count.return_value = 0

    client = MagicMock()
    client.import_keys.return_value = {"loaded": 1}

    with (
        patch.object(
            auth_bridge, "gateway_loadable_keys", side_effect=[first_qs, recheck_qs]
        ),
        patch.object(auth_bridge, "server_metadata_for_keys", return_value={}),
        patch.object(
            auth_bridge,
            "gateway_key_payload",
            side_effect=lambda key, **_kw: {"id": key.gateway_key_id},
        ),
        patch.object(auth_bridge, "_live_keys", return_value=unrecoverable_qs),
    ):
        loaded = auth_bridge._restore_missing_keys(
            client, org=None, gateway_key_ids=set()
        )

    assert loaded == 1
    client.import_keys.assert_called_once_with([{"id": "gw-live"}])


def test_revoke_on_gateway_records_error_without_stopping_batch() -> None:
    client = MagicMock()
    client.revoke_key.side_effect = [
        GatewayClientError("gateway down", status_code=502),
        None,
    ]

    with patch.object(auth_bridge.logger, "warning") as mock_warn:
        first_ok = auth_bridge._revoke_on_gateway(client, "gw-fail")
        second_ok = auth_bridge._revoke_on_gateway(client, "gw-ok")

    assert first_ok is False
    assert second_ok is True
    assert client.revoke_key.call_count == 2
    mock_warn.assert_called_once()


def test_retire_key_treats_gateway_404_as_revoked() -> None:
    client = MagicMock()
    client.revoke_key.side_effect = GatewayClientError("not found", status_code=404)
    api_key = MagicMock(gateway_key_id="gw-missing-404")

    with (
        patch.object(auth_bridge, "get_gateway_client", return_value=client),
        patch.object(auth_bridge.transaction, "atomic"),
        patch.object(auth_bridge, "_mark_revoked") as mark_revoked,
    ):
        returned = auth_bridge.retire_key(api_key)

    assert returned is api_key
    mark_revoked.assert_called_once_with(api_key)
    api_key.delete.assert_called_once_with()
