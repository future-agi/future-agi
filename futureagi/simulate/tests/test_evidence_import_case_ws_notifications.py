"""Tests for EVIDENCE_IMPORT WebSocket notifications on EvidenceImportCase transitions."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessJob,
)
from simulate.services import evidence_drafts
from simulate.utils.websocket_notifications import EnvironmentUpdateResource
from sockets.org_scope import environment_updates_group

pytestmark = pytest.mark.django_db


class _ForcedRollbackError(RuntimeError):
    pass


def _group_calls(mock_layer: MagicMock) -> list[tuple[str, dict]]:
    return [
        (call.args[0], call.args[1]["payload"])
        for call in mock_layer.group_send.call_args_list
    ]


def _make_env_job(organization, workspace) -> HostedHarnessJob:
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"ev-ws-{uuid.uuid4().hex}",
        request_digest="sha256:" + "0" * 64,
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {}},
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
    )


def _make_import_and_cases(
    organization, workspace, count: int = 2, *, env_job: HostedHarnessJob | None = None
):
    if env_job is None:
        env_job = _make_env_job(organization, workspace)
    evidence_import = EvidenceImport.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=env_job,
        source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
    )
    cases = [
        EvidenceImportCase.no_workspace_objects.create(
            evidence_import=evidence_import,
            position=i,
            source_id=f"transcript-{i}",
            status=EvidenceImportCase.Status.PENDING,
            parts={},
        )
        for i in range(count)
    ]
    return env_job, evidence_import, cases


def test_case_status_transition_publishes_evidence_import_ws_after_commit(
    organization, workspace, django_capture_on_commit_callbacks
):
    env_job, evidence_import, cases = _make_import_and_cases(organization, workspace)
    case = cases[0]
    layer = MagicMock(group_send=AsyncMock())

    # Rolled-back transition must not publish.
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with pytest.raises(_ForcedRollbackError):
            with transaction.atomic():
                case.status = EvidenceImportCase.Status.DRAFTED
                case.save(update_fields=["status", "updated_at"])
                raise _ForcedRollbackError("rollback")

    assert _group_calls(layer) == []

    # Committed transitions (DRAFTED, BLOCKED, reproduction update) publish to the
    # org/workspace group once for the import, not once per case.
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with transaction.atomic():
            case.status = EvidenceImportCase.Status.DRAFTED
            case.save(update_fields=["status", "updated_at"])

        cases[1].status = EvidenceImportCase.Status.BLOCKED
        cases[1].reason = "Drafting failed"
        cases[1].reason_code = EvidenceImportCase.ReasonCode.DRAFTING_FAILED
        cases[1].save(update_fields=["status", "reason", "reason_code", "updated_at"])

        case.reproduction = {"status": "reproduced", "trials": 1}
        case.save(update_fields=["reproduction", "updated_at"])

    calls = _group_calls(layer)
    assert [group for group, _ in calls] == [
        environment_updates_group(organization.id, workspace.id)
    ]
    payload = calls[0][1]
    assert payload["type"] == "environment_update"
    assert payload["data"]["resource"] == EnvironmentUpdateResource.EVIDENCE_IMPORT
    assert payload["data"]["environment_id"] == str(env_job.id)
    assert payload["data"]["import_id"] == str(evidence_import.id)


def test_a_batch_of_cases_publishes_one_update_per_import(
    organization, workspace, django_capture_on_commit_callbacks
):
    env_job, first_import, _cases = _make_import_and_cases(
        organization, workspace, count=12
    )
    _env_job, second_import, _cases = _make_import_and_cases(
        organization, workspace, count=3, env_job=env_job
    )
    uncached = list(
        EvidenceImportCase.no_workspace_objects.filter(evidence_import=first_import)
    ) + list(
        EvidenceImportCase.no_workspace_objects.filter(evidence_import=second_import)
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
        CaptureQueriesContext(connection) as queries,
    ):
        for case in uncached:
            case.status = EvidenceImportCase.Status.DRAFTED
            case.save(update_fields=["status", "updated_at"])

    assert [payload["data"]["import_id"] for _, payload in _group_calls(layer)] == [
        str(first_import.id),
        str(second_import.id),
    ]
    import_reads = [
        query["sql"]
        for query in queries.captured_queries
        if f'FROM "{EvidenceImport._meta.db_table}"' in query["sql"]
    ]
    assert len(import_reads) == 2


def test_an_update_rolled_back_with_its_savepoint_is_published_again(
    organization, workspace, django_capture_on_commit_callbacks
):
    _env_job, evidence_import, cases = _make_import_and_cases(organization, workspace)
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with pytest.raises(_ForcedRollbackError):
            with transaction.atomic():
                cases[0].status = EvidenceImportCase.Status.DRAFTED
                cases[0].save(update_fields=["status", "updated_at"])
                raise _ForcedRollbackError("rollback")
        cases[1].status = EvidenceImportCase.Status.BLOCKED
        cases[1].save(update_fields=["status", "updated_at"])

    assert [payload["data"]["import_id"] for _, payload in _group_calls(layer)] == [
        str(evidence_import.id)
    ]


def test_pending_create_and_non_status_case_saves_do_not_spam_ws(
    organization, workspace, django_capture_on_commit_callbacks
):
    # Create env_job before capturing WS callbacks so HostedHarnessJob post_save
    # does not mix a HARNESS_JOB event into the EvidenceImport/Case assertion.
    env_job = _make_env_job(organization, workspace)
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        _env_job, _evidence_import, cases = _make_import_and_cases(
            organization, workspace, count=2, env_job=env_job
        )
        # Non-status saves must not emit WS updates.
        cases[0].draft_notes = {"happened": "noted", "assumptions": []}
        cases[0].save(update_fields=["draft_notes", "updated_at"])
        cases[0].duplicate_of = cases[1]
        cases[0].save(update_fields=["duplicate_of", "updated_at"])

    assert _group_calls(layer) == []


def test_case_signal_resolves_metadata_when_evidence_import_not_cached(
    organization, workspace, django_capture_on_commit_callbacks
):
    env_job, evidence_import, cases = _make_import_and_cases(
        organization, workspace, count=1
    )
    fresh_case = EvidenceImportCase.no_workspace_objects.get(id=cases[0].id)
    assert "evidence_import" not in fresh_case._state.fields_cache
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        fresh_case.status = EvidenceImportCase.Status.DRAFTED
        fresh_case.save(update_fields=["status", "updated_at"])

    calls = _group_calls(layer)
    assert len(calls) == 1
    assert calls[0][0] == environment_updates_group(organization.id, workspace.id)
    assert calls[0][1]["data"]["environment_id"] == str(env_job.id)
    assert calls[0][1]["data"]["import_id"] == str(evidence_import.id)


def test_stop_batches_already_stopped_bulk_reset_emits_ws_update(
    organization, workspace, django_capture_on_commit_callbacks
):
    env_job, evidence_import, cases = _make_import_and_cases(
        organization, workspace, count=1
    )
    EvidenceImport.no_workspace_objects.filter(id=evidence_import.id).update(
        drafting_stopped_at=timezone.now(),
        drafting_stopped_reason=EvidenceImport.StopReason.USER,
    )
    EvidenceImportCase.no_workspace_objects.filter(id=cases[0].id).update(
        status=EvidenceImportCase.Status.QUEUED
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        evidence_drafts.stop_batches(evidence_import)

    cases[0].refresh_from_db()
    assert cases[0].status == EvidenceImportCase.Status.PENDING
    calls = _group_calls(layer)
    assert len(calls) == 1
    assert calls[0][0] == environment_updates_group(organization.id, workspace.id)
    assert calls[0][1]["data"]["resource"] == EnvironmentUpdateResource.EVIDENCE_IMPORT
    assert calls[0][1]["data"]["environment_id"] == str(env_job.id)
    assert calls[0][1]["data"]["import_id"] == str(evidence_import.id)
    assert calls[0][1]["data"]["state"] == EvidenceImportCase.Status.PENDING
