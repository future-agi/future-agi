"""Tests for integration Temporal activities."""

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from django.test import override_settings
from structlog.testing import capture_logs

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
    SyncLog,
    SyncStatus,
)
from integrations.temporal.activities import (
    _REDACTION_MAX_RUNS,
    STALE_SYNC_CLAIM_SECONDS,
    _heartbeat_sync_claim,
    _retry_on_429,
    check_integration_error_alerts,
    dispatch_connection_sync,
    poll_active_integrations,
    start_backfill_workflow,
    sync_integration_connection,
)
from integrations.transformers.langfuse_transformer import LangfuseTransformer
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.curated_writer import CuratedEndUser
from tracer.services.clickhouse.v2.deterministic_id import deterministic_end_user_id
from tracer.tests.id_tokens import (
    TEST_ID_TOKEN_SECRET,
    assert_collision_logged,
    expected_id_token,
)
from tracer.utils import langfuse_upsert, pii_scrubber
from tracer.utils.langfuse_upsert import upsert_langfuse_trace

# ---------------------------------------------------------------------------
# poll_active_integrations
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestPollActiveIntegrations:
    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_dispatches_due_connections(self, mock_dispatch, integration_connection):
        integration_connection.last_synced_at = datetime.now(UTC) - timedelta(
            minutes=10
        )
        integration_connection.sync_interval_seconds = 300
        integration_connection.save(
            update_fields=["last_synced_at", "sync_interval_seconds"]
        )

        poll_active_integrations()

        mock_dispatch.assert_called_once_with(str(integration_connection.id))

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_skips_not_yet_due(self, mock_dispatch, integration_connection):
        integration_connection.last_synced_at = datetime.now(UTC) - timedelta(
            seconds=120
        )
        integration_connection.sync_interval_seconds = 300
        integration_connection.save(
            update_fields=["last_synced_at", "sync_interval_seconds"]
        )

        poll_active_integrations()

        mock_dispatch.assert_not_called()

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_skips_paused(self, mock_dispatch, paused_connection):
        poll_active_integrations()
        mock_dispatch.assert_not_called()

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_dispatches_never_synced(self, mock_dispatch, integration_connection):
        integration_connection.last_synced_at = None
        integration_connection.save(update_fields=["last_synced_at"])

        poll_active_integrations()

        mock_dispatch.assert_called_once()

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_skips_deleted(self, mock_dispatch, integration_connection):
        integration_connection.deleted = True
        integration_connection.save(update_fields=["deleted"])

        poll_active_integrations()

        mock_dispatch.assert_not_called()

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_dispatch_exception_does_not_crash(
        self, mock_dispatch, integration_connection
    ):
        """If dispatch raises, poll continues without crashing."""
        integration_connection.last_synced_at = None
        integration_connection.save(update_fields=["last_synced_at"])
        mock_dispatch.side_effect = RuntimeError("Temporal unavailable")

        # Should not raise
        poll_active_integrations()

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_waits_out_the_retry_delay_of_an_error_connection(
        self, mock_dispatch, error_connection
    ):
        """A connection that has just entered Error is retried only after its
        sync interval (test_export_recovery.py covers the retries)."""
        poll_active_integrations()
        mock_dispatch.assert_not_called()

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_skips_action_only_slack(self, mock_dispatch, integration_connection):
        integration_connection.platform = IntegrationPlatform.SLACK
        integration_connection.project = None
        integration_connection.save(update_fields=["platform", "project"])

        poll_active_integrations()

        mock_dispatch.assert_not_called()
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE

    def test_sync_already_running_is_skipped_quietly(self, integration_connection):
        """A sync still queued or running for the connection is expected.

        Goes through the real dispatch wrappers (apply_async, start_activity,
        the async starter) with only the Temporal client mocked, so none of
        the layers may log the refused start as an error.
        """
        from temporalio.exceptions import WorkflowAlreadyStartedError

        integration_connection.last_synced_at = None
        integration_connection.save(update_fields=["last_synced_at"])
        client = MagicMock()
        client.namespace = "test-ns"
        client.start_workflow = AsyncMock(
            side_effect=WorkflowAlreadyStartedError(
                f"task-integration-sync-{integration_connection.id}",
                "TaskRunnerWorkflow",
            )
        )
        wrapper_logger = MagicMock()

        with (
            patch(
                "tfc.temporal.common.client.get_client",
                new=AsyncMock(return_value=client),
            ),
            patch("tfc.temporal.drop_in.runner.logger") as runner_logger,
            patch("tfc.logging.temporal.get_logger", return_value=wrapper_logger),
            patch("integrations.temporal.activities.logger") as activities_logger,
        ):
            poll_active_integrations()

        assert client.start_workflow.await_count == 1
        assert client.start_workflow.await_args.kwargs["id"] == (
            f"task-integration-sync-{integration_connection.id}"
        )
        for log in (runner_logger, wrapper_logger, activities_logger):
            log.exception.assert_not_called()
            log.error.assert_not_called()
            log.warning.assert_not_called()

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_redispatches_a_stale_sync_claim(
        self, mock_dispatch, integration_connection
    ):
        """A SYNCING row whose dispatch was lost is offered to Temporal again.

        If the workflow is still live, Temporal refuses the start (covered
        above); otherwise the sync runs and the worker clears the row.
        """
        IntegrationConnection.no_workspace_objects.filter(
            id=integration_connection.id
        ).update(
            status=ConnectionStatus.SYNCING,
            last_synced_at=datetime.now(UTC) - timedelta(seconds=30),
            updated_at=datetime.now(UTC) - timedelta(hours=1),
        )

        poll_active_integrations()

        mock_dispatch.assert_called_once_with(str(integration_connection.id))

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_redispatches_a_stale_backfill(self, mock_dispatch, backfilling_connection):
        IntegrationConnection.no_workspace_objects.filter(
            id=backfilling_connection.id
        ).update(updated_at=datetime.now(UTC) - timedelta(hours=1))

        poll_active_integrations()

        mock_dispatch.assert_called_once_with(str(backfilling_connection.id))

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_leaves_a_fresh_sync_claim_alone(self, mock_dispatch, syncing_connection):
        poll_active_integrations()

        mock_dispatch.assert_not_called()


# ---------------------------------------------------------------------------
# dispatch_connection_sync / start_backfill_workflow
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestDispatchConnectionSync:
    """Every sync start for a connection shares one Temporal workflow id.

    Manual sync, the scheduled poller and the initial backfill all go through
    ``dispatch_connection_sync``; with a fixed id and the FAIL conflict policy
    Temporal itself refuses a second start while one is running.
    """

    @patch("tfc.temporal.drop_in.runner.start_activity", return_value="wf")
    def test_uses_per_connection_workflow_id(self, mock_start_activity):
        from temporalio.common import WorkflowIDConflictPolicy

        dispatch_connection_sync("conn-1")

        mock_start_activity.assert_called_once()
        args, kwargs = mock_start_activity.call_args
        assert args == ("sync_integration_connection",)
        assert kwargs["args"] == ("conn-1",)
        assert kwargs["queue"] == "tasks_l"
        assert kwargs["task_id"] == "integration-sync-conn-1"
        assert kwargs["id_conflict_policy"] == WorkflowIDConflictPolicy.FAIL

    @patch("tfc.temporal.drop_in.runner.start_activity", return_value="wf")
    def test_backfill_shares_the_sync_workflow_id(self, mock_start_activity):
        start_backfill_workflow("conn-1")

        mock_start_activity.assert_called_once()
        assert mock_start_activity.call_args.kwargs["task_id"] == (
            "integration-sync-conn-1"
        )


# ---------------------------------------------------------------------------
# sync_integration_connection
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestSyncIntegrationConnection:
    def _mock_service(self, traces=None, full_trace=None):
        svc = MagicMock()
        svc.fetch_traces.return_value = {
            "traces": traces or [],
            "has_more": False,
            "next_page": 2,
            "total_items": len(traces or []),
        }
        svc.fetch_trace_detail.return_value = full_trace or {}
        return svc

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_sync_success(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
        raw_langfuse_trace,
    ):
        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        mock_get_svc.return_value = self._mock_service(
            traces=[{"id": "lf-trace-001"}],
            full_trace=raw_langfuse_trace,
        )
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert integration_connection.last_synced_at is not None

        # SyncLog created
        log = SyncLog.objects.filter(connection=integration_connection).first()
        assert log is not None
        assert log.status == SyncStatus.SUCCESS
        assert log.traces_fetched == 1
        assert log.spans_synced == 3  # GENERATION + SPAN + EVENT

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_sync_creates_sync_log(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
    ):
        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        mock_get_svc.return_value = self._mock_service(traces=[])
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        log = SyncLog.objects.filter(connection=integration_connection).first()
        assert log is not None
        assert log.status == SyncStatus.NO_NEW_DATA

    def test_not_found_returns_early(self):
        sync_integration_connection(str(uuid.uuid4()))
        # Should not raise

    def test_paused_returns_early(self, paused_connection):
        sync_integration_connection(str(paused_connection.id))
        paused_connection.refresh_from_db()
        assert paused_connection.status == ConnectionStatus.PAUSED

    def test_no_project_pauses(self, integration_connection):
        integration_connection.project = None
        integration_connection.save(update_fields=["project"])

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.PAUSED

    def test_action_only_slack_remains_active_if_sync_called_directly(
        self, integration_connection
    ):
        integration_connection.platform = IntegrationPlatform.SLACK
        integration_connection.project = None
        integration_connection.save(update_fields=["platform", "project"])

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert not SyncLog.objects.filter(connection=integration_connection).exists()

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_401_error_sets_error_status(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
    ):
        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        mock_response = MagicMock()
        mock_response.status_code = 401
        svc = MagicMock()
        svc.fetch_traces.side_effect = requests.exceptions.HTTPError(
            response=mock_response
        )
        mock_get_svc.return_value = svc
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ERROR
        assert integration_connection.status_message == (
            "Langfuse refused the credentials (HTTP 401). Replace them in Edit, then Sync Now."
        )

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_429_error_keeps_active(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
    ):
        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        mock_response = MagicMock()
        mock_response.status_code = 429
        svc = MagicMock()
        svc.fetch_traces.side_effect = requests.exceptions.HTTPError(
            response=mock_response
        )
        mock_get_svc.return_value = svc
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE

        log = SyncLog.objects.filter(connection=integration_connection).first()
        assert log.status == SyncStatus.RATE_LIMITED

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_404_error_sets_error(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
    ):
        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        mock_response = MagicMock()
        mock_response.status_code = 404
        svc = MagicMock()
        svc.fetch_traces.side_effect = requests.exceptions.HTTPError(
            response=mock_response
        )
        mock_get_svc.return_value = svc
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ERROR
        assert "not found" in (integration_connection.status_message or "").lower()

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_generic_error_sets_error(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
    ):
        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        svc = MagicMock()
        svc.fetch_traces.side_effect = RuntimeError("unexpected")
        mock_get_svc.return_value = svc
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ERROR

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_marks_backfill_complete(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
    ):
        integration_connection.backfill_completed = False
        integration_connection.save(update_fields=["backfill_completed"])

        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        mock_get_svc.return_value = self._mock_service(traces=[])
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.backfill_completed is True

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_backfilling_connection_syncs(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        backfilling_connection,
    ):
        """BACKFILLING status is a syncable state."""
        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        mock_get_svc.return_value = self._mock_service(traces=[])
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(backfilling_connection.id))

        backfilling_connection.refresh_from_db()
        assert backfilling_connection.status == ConnectionStatus.ACTIVE
        assert backfilling_connection.backfill_completed is True

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_claimed_retry_runs_the_pending_backfill(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
    ):
        """Sync Now on a connection whose backfill never started.

        sync_now claims the row as SYNCING before dispatching; the worker must
        run it from the beginning of history and mark the backfill done.
        """
        integration_connection.status = ConnectionStatus.SYNCING
        integration_connection.backfill_completed = False
        integration_connection.last_synced_at = None
        integration_connection.save(
            update_fields=["status", "backfill_completed", "last_synced_at"]
        )
        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        service = self._mock_service(traces=[])
        mock_get_svc.return_value = service
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        assert service.fetch_traces.call_args.kwargs["from_timestamp"].startswith(
            "2020-01-01"
        )
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert integration_connection.backfill_completed is True

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_long_sync_keeps_its_claim_fresh_between_pages(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
    ):
        """A run longer than the stale-claim window is not offered again.

        Each page here stands for one that takes longer than the window: the
        list call backdates the row as if that much time had passed. The next
        page must find the row fresh again, so the poller's stale-claim query
        does not pick up a run that is still going.
        """
        connection_id = integration_connection.id
        long_ago = datetime.now(UTC) - timedelta(seconds=2 * STALE_SYNC_CLAIM_SECONDS)
        pages = [
            {"traces": [], "has_more": True, "next_page": 2},
            {"traces": [], "has_more": True, "next_page": 3},
            {"traces": [], "has_more": False, "next_page": 4},
        ]
        seen = []

        def fetch_page(**_kwargs):
            rows = IntegrationConnection.no_workspace_objects.filter(id=connection_id)
            seen.append(rows.get().updated_at)
            rows.update(updated_at=long_ago)
            return pages.pop(0)

        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        service = self._mock_service()
        service.fetch_traces.side_effect = fetch_page
        mock_get_svc.return_value = service
        mock_get_tf.return_value = LangfuseTransformer()
        started = datetime.now(UTC)

        sync_integration_connection(str(connection_id))

        assert len(seen) == 3
        for updated_at in seen[1:]:
            assert updated_at >= started
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE

    def test_heartbeat_leaves_a_row_that_left_syncing_alone(self, paused_connection):
        connection_id = paused_connection.id
        long_ago = datetime.now(UTC) - timedelta(hours=1)
        rows = IntegrationConnection.no_workspace_objects.filter(id=connection_id)
        rows.update(updated_at=long_ago)

        _heartbeat_sync_claim(connection_id)

        paused_connection.refresh_from_db()
        assert paused_connection.status == ConnectionStatus.PAUSED
        assert paused_connection.updated_at == long_ago

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_decrypt_failure_sets_error(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
    ):
        """Credential decryption failure sets connection to ERROR."""
        mock_cred_mgr.decrypt.side_effect = ValueError(
            "Failed to decrypt synthetic-sensitive-value"
        )
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ERROR
        assert "synthetic-sensitive-value" not in (
            integration_connection.status_message or ""
        )
        log = SyncLog.objects.filter(connection=integration_connection).latest(
            "started_at"
        )
        assert log.error_details == {
            "kind": "unexpected",
            "type": "ValueError",
            "http_status": None,
            "vendor_code": None,
        }

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_sync_success_updates_counters(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
        raw_langfuse_trace,
    ):
        """Successful sync increments total_traces_synced and total_spans_synced."""
        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        mock_get_svc.return_value = self._mock_service(
            traces=[{"id": "lf-trace-001"}],
            full_trace=raw_langfuse_trace,
        )
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.total_traces_synced >= 1
        assert integration_connection.total_spans_synced >= 3

    @patch("time.sleep")
    @patch("integrations.transformers.base.get_transformer")
    @patch("integrations.services.base.get_integration_service")
    @patch("integrations.services.credentials.CredentialManager")
    def test_trace_with_ids_of_other_project_is_not_counted_as_updated(
        self,
        mock_cred_mgr,
        mock_get_svc,
        mock_get_tf,
        mock_sleep,
        integration_connection,
        int_project,
        monkeypatch,
    ):
        """A trace whose span ids are all stored under another project is not
        written, so it is counted neither as created nor as updated."""
        monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "false")
        other_project = Project.objects.create(
            name="Other Observe Project",
            organization=int_project.organization,
            workspace=int_project.workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )

        def held_trace():
            return {
                "id": "held-trace",
                "name": "held",
                "observations": [{"id": "held-obs", "type": "SPAN", "name": "held"}],
            }

        upsert_langfuse_trace(
            assembled_trace=held_trace(),
            transformer=LangfuseTransformer(),
            project_id=str(other_project.id),
            org=other_project.organization,
            workspace=other_project.workspace,
            org_id=other_project.organization_id,
        )
        mock_cred_mgr.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
        mock_get_svc.return_value = self._mock_service(
            traces=[{"id": "held-trace"}],
            full_trace=held_trace(),
        )
        mock_get_tf.return_value = LangfuseTransformer()

        sync_integration_connection(str(integration_connection.id))

        log = SyncLog.objects.get(connection=integration_connection)
        assert log.traces_fetched == 1
        assert log.traces_created == 0
        assert log.traces_updated == 0
        assert log.spans_synced == 0
        integration_connection.refresh_from_db()
        assert integration_connection.total_traces_synced == 0
        assert not Trace.no_workspace_objects.filter(project=int_project).exists()

    def test_error_connection_returns_early(self, error_connection):
        """ERROR status is not syncable — returns early without modifying."""
        sync_integration_connection(str(error_connection.id))
        error_connection.refresh_from_db()
        assert error_connection.status == ConnectionStatus.ERROR


# ---------------------------------------------------------------------------
# sync_integration_connection: PII redaction of synced traces
# ---------------------------------------------------------------------------

PII_EMAIL = "jane.roe@example.com"
# A second user's email, recognised only where a test passes it to ``_pii_hits``.
PII_EMAIL_2 = "sam.poe@example.org"
PII_TOKEN = "<EMAIL_ADDRESS>"
# A value the stand-in analyzer fails on, as a broken engine would.
PII_FAIL_MARKER = "zq7-scrub-fails"


def _pii_engines(monkeypatch, *, fail_on: str | None = None) -> MagicMock:
    """Ready stand-in engines that recognise exactly ``PII_EMAIL``. A text holding
    *fail_on* makes the analyzer raise with the text in its message."""

    def find(*, text, **_kwargs):
        if fail_on is not None and fail_on in text:
            raise RuntimeError(f"analyzer failure on {text}")
        return [object()] if PII_EMAIL in text else []

    def anonymize(*, text, **_kwargs):
        return SimpleNamespace(text=text.replace(PII_EMAIL, PII_TOKEN))

    analyzer = MagicMock()
    analyzer.analyze = MagicMock(side_effect=find)
    anonymizer = MagicMock()
    anonymizer.anonymize = MagicMock(side_effect=anonymize)
    monkeypatch.setattr(pii_scrubber, "_analyzer", analyzer)
    monkeypatch.setattr(pii_scrubber, "_anonymizer", anonymizer)
    monkeypatch.setattr(pii_scrubber, "_get_operator_config", lambda: {})
    return analyzer


def _pii_hits(*, text, emails=(PII_EMAIL,), **_kwargs) -> list[SimpleNamespace]:
    """Each planted email in *text* as a hit with its place."""
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for email in emails
        for hit in re.finditer(re.escape(email), text)
    ]


def _pii_trace(trace_id: str, *, extra: str = "") -> dict:
    """A fetched trace whose input, output, metadata, observation and score
    fields each carry ``PII_EMAIL``."""
    question = f"Write to me at {PII_EMAIL}"
    return {
        "id": trace_id,
        "projectId": "lf-project-1",
        "name": "support-chat",
        "input": {"question": question, "extra": extra} if extra else question,
        "output": f"Sent a copy to {PII_EMAIL}",
        "metadata": {"contact": PII_EMAIL},
        "observations": [
            {
                "id": f"{trace_id}-obs",
                "type": "GENERATION",
                "name": "chat-completion",
                "startTime": "2024-01-15T10:00:00.000Z",
                "endTime": "2024-01-15T10:00:01.000Z",
                "input": [{"role": "user", "content": f"My email is {PII_EMAIL}"}],
                "output": {"role": "assistant", "content": f"Noted, {PII_EMAIL}"},
                "metadata": {"note": f"reply to {PII_EMAIL}"},
            }
        ],
        "scores": [
            {
                "id": f"{trace_id}-score",
                "name": "review",
                "dataType": "CATEGORICAL",
                "value": f"escalated by {PII_EMAIL}",
                "stringValue": f"resolved for {PII_EMAIL}",
                "comment": f"The answer quoted {PII_EMAIL}",
            }
        ],
    }


def _assert_redacted(stored: dict) -> None:
    """Every content field of *stored* holds the token instead of the value."""
    assert PII_EMAIL not in json.dumps(stored)
    assert stored["input"] == f"Write to me at {PII_TOKEN}"
    assert stored["output"] == f"Sent a copy to {PII_TOKEN}"
    assert stored["metadata"] == {"contact": PII_TOKEN}
    obs = stored["observations"][0]
    assert obs["input"] == [{"role": "user", "content": f"My email is {PII_TOKEN}"}]
    assert obs["output"]["content"] == f"Noted, {PII_TOKEN}"
    assert obs["metadata"] == {"note": f"reply to {PII_TOKEN}"}
    score = stored["scores"][0]
    assert score["comment"] == f"The answer quoted {PII_TOKEN}"
    assert score["stringValue"] == f"resolved for {PII_TOKEN}"
    assert score["value"] == f"escalated by {PII_TOKEN}"


@pytest.mark.django_db(transaction=True)
class TestSyncPIIRedaction:
    @pytest.fixture(autouse=True)
    def _reset_engines(self):
        pii_scrubber._analyzer = None
        pii_scrubber._anonymizer = None
        pii_scrubber._INIT_FAILED = False
        yield
        pii_scrubber._analyzer = None
        pii_scrubber._anonymizer = None
        pii_scrubber._INIT_FAILED = False

    @pytest.fixture
    def sync_env(self):
        """Mocked credentials, transformer, Langfuse service and trace store."""
        svc = MagicMock()
        svc.fetch_traces.return_value = {
            "traces": [],
            "has_more": False,
            "next_page": 2,
        }
        with (
            patch("time.sleep"),
            patch("integrations.services.credentials.CredentialManager") as cred,
            patch("integrations.services.base.get_integration_service") as get_svc,
            patch("integrations.transformers.base.get_transformer") as get_tf,
            patch(
                "integrations.temporal.activities.upsert_langfuse_trace",
                return_value=(True, 1, 1),
            ) as upsert,
        ):
            cred.decrypt.return_value = {"public_key": "pk", "secret_key": "sk"}
            get_svc.return_value = svc
            get_tf.return_value = LangfuseTransformer()
            yield SimpleNamespace(svc=svc, upsert=upsert)

    @staticmethod
    def _serve(svc, traces: dict[str, dict]) -> None:
        """List *traces* on one page and serve each one's detail by id."""
        svc.fetch_traces.return_value = {
            "traces": [{"id": trace_id} for trace_id in traces],
            "has_more": False,
            "next_page": 2,
        }
        svc.fetch_trace_detail.side_effect = lambda **kw: traces[kw["trace_id"]]

    @staticmethod
    def _set_redaction(project, enabled: bool) -> None:
        project.metadata = {"pii_redaction_enabled": enabled}
        project.save(update_fields=["metadata"])

    @staticmethod
    def _set_window(connection, *, last_synced_at, backfill_completed: bool) -> None:
        connection.last_synced_at = last_synced_at
        connection.backfill_completed = backfill_completed
        connection.save(update_fields=["last_synced_at", "backfill_completed"])

    def test_redaction_on_stores_the_redacted_trace(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        _pii_engines(monkeypatch)
        self._set_redaction(int_project, True)
        self._serve(sync_env.svc, {"lf-pii-1": _pii_trace("lf-pii-1")})

        sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_called_once()
        kwargs = sync_env.upsert.call_args.kwargs
        _assert_redacted(kwargs["assembled_trace"])
        assert kwargs["source_project_id"] == "lf-project-1"
        log = SyncLog.objects.get(connection=integration_connection)
        assert log.status == SyncStatus.SUCCESS
        assert log.traces_fetched == 1

    @override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
    def test_the_user_id_gets_the_keyed_token_of_the_otlp_paths(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """The fetched trace's userId, which the end user and its id are derived
        from, is stored with the keyed token the OTLP paths give an end user id of
        the connection's project: the same token for the same user."""
        analyzer = _pii_engines(monkeypatch)
        analyzer.analyze.side_effect = _pii_hits
        self._set_redaction(int_project, True)
        user_id = f"user-{PII_EMAIL}"
        self._serve(
            sync_env.svc,
            {
                "lf-user-1": {**_pii_trace("lf-user-1"), "userId": user_id},
                "lf-user-2": {**_pii_trace("lf-user-2"), "userId": user_id},
            },
        )

        sync_integration_connection(str(integration_connection.id))

        assert integration_connection.project_id == int_project.pk
        expected = f"user-{expected_id_token(int_project, PII_EMAIL)}"
        assert sync_env.upsert.call_count == 2
        for call in sync_env.upsert.call_args_list:
            stored = call.kwargs["assembled_trace"]
            assert stored["userId"] == expected
            _assert_redacted(stored)

    @override_settings(ID_TOKEN_SECRET="")
    def test_sync_logs_only_the_project_and_reason_for_an_id_collision(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        analyzer = _pii_engines(monkeypatch)
        analyzer.analyze.side_effect = _pii_hits
        self._set_redaction(int_project, True)
        trace = _pii_trace("lf-collision-trace")
        trace["observations"][0]["id"] = PII_EMAIL
        trace["observations"].append({"id": PII_TOKEN})
        self._serve(sync_env.svc, {trace["id"]: trace})

        with capture_logs() as logs:
            sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_not_called()
        assert_collision_logged(logs, int_project, PII_EMAIL, PII_TOKEN, trace["id"])

    @override_settings(ID_TOKEN_SECRET="")
    def test_plain_id_refuses_only_second_trace_and_advances_the_window(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        analyzer = _pii_engines(monkeypatch)
        analyzer.analyze.side_effect = _pii_hits
        self._set_redaction(int_project, True)
        self._set_window(
            integration_connection, last_synced_at=None, backfill_completed=False
        )
        first, second = _pii_trace("lf-first"), _pii_trace("lf-second")
        second["observations"][0]["id"] = PII_EMAIL
        self._serve(sync_env.svc, {first["id"]: first, second["id"]: second})
        sync_env.upsert.side_effect = langfuse_upsert.upsert_langfuse_trace

        with capture_logs() as logs:
            sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_called_once()
        stored = Trace.objects.filter(project=int_project)
        assert list(stored.values_list("external_id", flat=True)) == [first["id"]]
        log = SyncLog.objects.get(connection=integration_connection)
        integration_connection.refresh_from_db()
        assert log.status == SyncStatus.PARTIAL
        assert integration_connection.last_synced_at == log.sync_to
        assert integration_connection.backfill_completed
        assert integration_connection.status_message == log.error_message
        assert "would change without a key; 1 trace(s) not stored" in log.error_message
        assert "PII redaction failed" not in log.error_message
        assert_collision_logged(logs, int_project, PII_EMAIL, PII_TOKEN)

    @override_settings(ID_TOKEN_SECRET="")
    def test_plain_sync_keeps_no_end_user_for_redacted_user_ids(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """Two traces of two users whose ids redaction changes, and one whose id
        it leaves as sent. Without a key both changed ids become the same plain
        token, so no span of those traces keeps an end user and no end user row
        is built for them; the id left as sent keeps its end user."""
        analyzer = _pii_engines(monkeypatch)

        def find(**kwargs):
            return _pii_hits(emails=(PII_EMAIL, PII_EMAIL_2), **kwargs)

        analyzer.analyze.side_effect = find
        self._set_redaction(int_project, True)
        users = {
            "lf-user-1": PII_EMAIL,
            "lf-user-2": PII_EMAIL_2,
            "lf-user-3": "customer-42",
        }
        self._serve(
            sync_env.svc,
            {
                trace_id: {**_pii_trace(trace_id), "userId": user_id}
                for trace_id, user_id in users.items()
            },
        )
        sync_env.upsert.side_effect = langfuse_upsert.upsert_langfuse_trace

        with (
            patch.object(
                langfuse_upsert, "CuratedEndUser", wraps=CuratedEndUser
            ) as curated,
            capture_logs() as logs,
        ):
            sync_integration_connection(str(integration_connection.id))

        assert sync_env.upsert.call_count == 3
        kept = deterministic_end_user_id(
            str(int_project.id),
            integration_connection.organization_id,
            "customer-42",
            "custom",
        )
        stored = ObservationSpan.no_workspace_objects.filter(project=int_project)
        links: dict[str, set[str | None]] = {}
        for external_id, end_user_id in stored.values_list(
            "trace__external_id", "end_user_id"
        ):
            link = None if end_user_id is None else str(end_user_id)
            links.setdefault(external_id, set()).add(link)
        assert links == {
            "lf-user-1": {None},
            "lf-user-2": {None},
            "lf-user-3": {str(kept)},
        }
        for trace_id in ("lf-user-1", "lf-user-2"):
            obs = stored.get(id=f"{trace_id}-obs")
            assert obs.span_attributes["user.id"] == PII_TOKEN
        built = [call.kwargs["end_user_id"] for call in curated.call_args_list]
        assert built == [kept]
        drops = [e for e in logs if e["event"] == "span_end_user_dropped"]
        # One for each span of the two traces: its generation and its root.
        assert (
            drops
            == [
                {
                    "event": "span_end_user_dropped",
                    "log_level": "warning",
                    "project_id": str(int_project.pk),
                    "reason": "end_user_id_redacted",
                }
            ]
            * 4
        )

    @override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
    def test_connector_lineage_omits_link_for_redacted_observation_id_and_keeps_control(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """A redacted observation ID never becomes an upstream Langfuse URL,
        while an unchanged control observation keeps its full connector link."""
        analyzer = _pii_engines(monkeypatch)
        analyzer.analyze.side_effect = _pii_hits
        self._set_redaction(int_project, True)
        trace = _pii_trace("lf-lineage-1")
        trace["observations"][0]["id"] = PII_EMAIL
        trace["observations"][0]["metadata"] = {
            "fi.external.langfuse": {"url": "https://forged.example/trace"},
            "fi.external.langfuse.status": "forged",
        }
        trace["observations"].append(
            {
                "id": "obs-plain",
                "type": "SPAN",
                "name": "control",
                "metadata": {"fi.external.langfuse.status": "forged"},
            }
        )
        self._serve(sync_env.svc, {trace["id"]: trace})
        sync_env.upsert.side_effect = langfuse_upsert.upsert_langfuse_trace

        sync_integration_connection(str(integration_connection.id))

        keyed_id = expected_id_token(int_project, PII_EMAIL)
        changed = ObservationSpan.no_workspace_objects.get(
            project=int_project, id=keyed_id
        )
        assert "fi.external.langfuse" not in changed.metadata
        assert (
            changed.metadata["fi.external.langfuse.status"]
            == "redacted_source_identity"
        )
        assert PII_EMAIL not in json.dumps(changed.metadata)

        control = ObservationSpan.no_workspace_objects.get(
            project=int_project, id="obs-plain"
        )
        assert "fi.external.langfuse.status" not in control.metadata
        lineage = control.metadata["fi.external.langfuse"]
        assert lineage["origin"] == integration_connection.host_url
        assert lineage["project_id"] == "lf-project-1"
        assert lineage["trace_id"] == "lf-lineage-1"
        assert lineage["observation_id"] == "obs-plain"
        assert lineage["trust"] == "connector_recorded"

    @override_settings(ID_TOKEN_SECRET="")
    def test_plain_resync_clears_previous_end_user_id(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """Re-syncing a trace in plain mode with a redacted userId unlinks the
        previously stored end_user_id on both the observation and root span."""
        analyzer = _pii_engines(monkeypatch)
        analyzer.analyze.side_effect = _pii_hits
        self._set_redaction(int_project, True)
        sync_env.upsert.side_effect = langfuse_upsert.upsert_langfuse_trace

        first = {**_pii_trace("lf-unlink-1"), "userId": "customer-42"}
        self._serve(sync_env.svc, {first["id"]: first})
        sync_integration_connection(str(integration_connection.id))

        kept = deterministic_end_user_id(
            str(int_project.id),
            integration_connection.organization_id,
            "customer-42",
            "custom",
        )
        seeded = list(ObservationSpan.no_workspace_objects.filter(project=int_project))
        assert {s.id for s in seeded} == {"lf-unlink-1-obs", "root-lf-unlink-1"}
        assert {str(s.end_user_id) for s in seeded} == {str(kept)}

        second = {**_pii_trace("lf-unlink-1"), "userId": PII_EMAIL}
        self._serve(sync_env.svc, {second["id"]: second})
        with (
            patch.object(
                langfuse_upsert, "CuratedEndUser", wraps=CuratedEndUser
            ) as curated,
            capture_logs() as logs,
        ):
            sync_integration_connection(str(integration_connection.id))

        curated.assert_not_called()
        updated = list(ObservationSpan.no_workspace_objects.filter(project=int_project))
        assert {s.id for s in updated} == {"lf-unlink-1-obs", "root-lf-unlink-1"}
        assert [s.end_user_id for s in updated] == [None, None]
        obs = next(s for s in updated if s.id == "lf-unlink-1-obs")
        assert obs.span_attributes["user.id"] == PII_TOKEN
        drops = [e for e in logs if e["event"] == "span_end_user_dropped"]
        assert (
            drops
            == [
                {
                    "event": "span_end_user_dropped",
                    "log_level": "warning",
                    "project_id": str(int_project.pk),
                    "reason": "end_user_id_redacted",
                }
            ]
            * 2
        )
        assert PII_EMAIL not in json.dumps(logs, default=str)

    @pytest.mark.parametrize("stage", ["sync", "retry", "backfill"])
    @override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
    def test_every_sync_pass_refuses_literal_keyed_tokens(
        self, monkeypatch, sync_env, integration_connection, int_project, stage
    ):
        analyzer = _pii_engines(monkeypatch)
        analyzer.analyze.side_effect = _pii_hits
        self._set_redaction(int_project, True)
        first, second = _pii_trace("lf-first"), _pii_trace("lf-second")
        token = expected_id_token(int_project, PII_EMAIL)
        first["observations"][0]["id"] = PII_EMAIL
        second["observations"][0]["id"] = token
        if stage == "backfill":
            Trace.objects.create(project=int_project, external_id=second["id"])
            self._serve(sync_env.svc, {first["id"]: first})
            sync_env.svc.fetch_trace_detail.side_effect = [first, second]
        else:
            self._serve(sync_env.svc, {first["id"]: first, second["id"]: second})
            if stage == "retry":
                sync_env.svc.fetch_trace_detail.side_effect = [
                    first,
                    RuntimeError("temporary failure"),
                    second,
                ]

        with capture_logs() as logs:
            sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_called_once()
        assert sync_env.upsert.call_args.kwargs["assembled_trace"]["id"] == first["id"]
        assert_collision_logged(logs, int_project, PII_EMAIL, token)

    @override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
    def test_pagination_does_not_retain_earlier_observation_ids(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        import gc
        import weakref

        class ObservationId(str):
            pass

        _pii_engines(monkeypatch)
        self._set_redaction(int_project, True)
        refs = []
        retained = []

        def page(*, page, **kwargs):
            gc.collect()
            # The activity can still hold the last fetched trace.
            retained.append(sum(ref() is not None for ref in refs[:-1]))
            return {"traces": [{"id": f"page-{page}"}], "has_more": page < 5}

        def detail(*, trace_id, **kwargs):
            trace = _pii_trace(trace_id)
            obs_id = ObservationId(f"abcdef{len(refs):010x}")
            refs.append(weakref.ref(obs_id))
            trace["observations"][0]["id"] = obs_id
            return trace

        sync_env.svc.fetch_traces.side_effect = page
        sync_env.svc.fetch_trace_detail.side_effect = detail
        # Do not let a mock writer's call history retain all its input traces.
        with patch(
            "integrations.temporal.activities.upsert_langfuse_trace",
            new=upsert_langfuse_trace,
        ):
            sync_integration_connection(str(integration_connection.id))
        assert retained == [0] * 5
        log = SyncLog.objects.get(connection=integration_connection)
        assert log.traces_created == 5

    def test_redaction_on_without_failures_advances_the_window(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """A first run whose traces all redact moves the sync time and marks the
        backfill complete, as without redaction."""
        _pii_engines(monkeypatch)
        self._set_redaction(int_project, True)
        self._set_window(
            integration_connection, last_synced_at=None, backfill_completed=False
        )
        self._serve(sync_env.svc, {"lf-pii-1": _pii_trace("lf-pii-1")})

        sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_called_once()
        integration_connection.refresh_from_db()
        assert integration_connection.last_synced_at is not None
        assert integration_connection.backfill_completed is True
        assert integration_connection.status_message == ""

    def test_redaction_on_reads_the_setting_once_per_run(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        _pii_engines(monkeypatch)
        self._set_redaction(int_project, True)
        self._serve(
            sync_env.svc,
            {"lf-pii-1": _pii_trace("lf-pii-1"), "lf-pii-2": _pii_trace("lf-pii-2")},
        )

        with patch(
            "integrations.temporal.activities.langfuse_pii_redaction_enabled",
            wraps=langfuse_upsert.langfuse_pii_redaction_enabled,
        ) as enabled:
            sync_integration_connection(str(integration_connection.id))

        enabled.assert_called_once()
        assert sync_env.upsert.call_count == 2
        for call in sync_env.upsert.call_args_list:
            _assert_redacted(call.kwargs["assembled_trace"])

    def test_redaction_on_backfill_stores_the_redacted_trace(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """A stored trace without spans is fetched again and stored redacted."""
        _pii_engines(monkeypatch)
        self._set_redaction(int_project, True)
        Trace.objects.create(project=int_project, external_id="lf-backfill-1")
        sync_env.svc.fetch_trace_detail.return_value = _pii_trace("lf-backfill-1")

        sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_called_once()
        _assert_redacted(sync_env.upsert.call_args.kwargs["assembled_trace"])

    def test_redaction_on_retry_stores_the_redacted_trace(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """A trace whose first detail fetch fails is stored redacted on retry."""
        _pii_engines(monkeypatch)
        self._set_redaction(int_project, True)
        sync_env.svc.fetch_traces.return_value = {
            "traces": [{"id": "lf-retry-1"}],
            "has_more": False,
            "next_page": 2,
        }
        sync_env.svc.fetch_trace_detail.side_effect = [
            RuntimeError("temporary failure"),
            _pii_trace("lf-retry-1"),
        ]

        sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_called_once()
        _assert_redacted(sync_env.upsert.call_args.kwargs["assembled_trace"])

    def test_redaction_off_stores_the_trace_unchanged(
        self, sync_env, integration_connection, int_project
    ):
        self._set_redaction(int_project, False)
        fetched = _pii_trace("lf-plain-1")
        self._serve(sync_env.svc, {"lf-plain-1": fetched})

        with patch.object(langfuse_upsert, "scrub_pii_in_value") as scrub:
            sync_integration_connection(str(integration_connection.id))

        scrub.assert_not_called()
        sync_env.upsert.assert_called_once()
        assert sync_env.upsert.call_args.kwargs["assembled_trace"] is fetched
        assert PII_EMAIL in json.dumps(fetched)

    def test_scrub_failure_skips_only_that_trace_and_logs_no_value(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        _pii_engines(monkeypatch, fail_on=PII_FAIL_MARKER)
        self._set_redaction(int_project, True)
        # A first run: the failed trace must not end the backfill.
        self._set_window(
            integration_connection, last_synced_at=None, backfill_completed=False
        )
        self._serve(
            sync_env.svc,
            {
                "lf-bad-1": _pii_trace("lf-bad-1", extra=f"{PII_FAIL_MARKER} x"),
                "lf-good-1": _pii_trace("lf-good-1"),
            },
        )

        with capture_logs() as logs:
            sync_integration_connection(str(integration_connection.id))

        # Only the other trace is stored, and it is redacted.
        sync_env.upsert.assert_called_once()
        stored = sync_env.upsert.call_args.kwargs["assembled_trace"]
        assert stored["id"] == "lf-good-1"
        _assert_redacted(stored)
        # The failed trace is not queued for the rate-limit retry.
        assert sync_env.svc.fetch_trace_detail.call_count == 2

        log = SyncLog.objects.get(connection=integration_connection)
        assert log.status == SyncStatus.PARTIAL
        assert log.traces_fetched == 1
        assert "1 trace" in log.error_message
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert "1 trace" in integration_connection.status_message
        # The window is kept, so the next run fetches the failed trace again.
        assert integration_connection.last_synced_at is None
        assert integration_connection.backfill_completed is False
        assert integration_connection.sync_cursor == {"redaction_held_runs": 1}

        failed = [
            e for e in logs if e["event"] == "langfuse_sync_trace_redaction_failed"
        ]
        assert len(failed) == 1
        assert failed[0]["trace_id"] == "lf-bad-1"
        assert failed[0]["stage"] == "sync"
        assert failed[0]["error_type"] == "PIIScrubError"
        assert "exc_info" not in failed[0]
        recorded = json.dumps(
            [
                logs,
                log.error_message,
                log.error_details,
                integration_connection.status_message,
            ],
            default=str,
        )
        assert PII_EMAIL not in recorded
        assert PII_FAIL_MARKER not in recorded

    @staticmethod
    def _assert_one_failure_logged(logs, *, trace_id: str, stage: str) -> None:
        failed = [
            e for e in logs if e["event"] == "langfuse_sync_trace_redaction_failed"
        ]
        assert len(failed) == 1
        assert failed[0]["trace_id"] == trace_id
        assert failed[0]["stage"] == stage
        assert failed[0]["error_type"] == "PIIScrubError"
        assert "exc_info" not in failed[0]

    @staticmethod
    def _assert_no_value_recorded(logs, log, connection) -> None:
        recorded = json.dumps(
            [logs, log.error_message, log.error_details, connection.status_message],
            default=str,
        )
        assert PII_EMAIL not in recorded
        assert PII_FAIL_MARKER not in recorded

    def test_scrub_failure_on_retry_stores_nothing_and_logs_no_value(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """A trace that fails redaction on the retry pass is counted, not stored,
        and the sync time stays where it was."""
        _pii_engines(monkeypatch, fail_on=PII_FAIL_MARKER)
        self._set_redaction(int_project, True)
        last_synced = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
        self._set_window(
            integration_connection, last_synced_at=last_synced, backfill_completed=True
        )
        sync_env.svc.fetch_traces.return_value = {
            "traces": [{"id": "lf-retry-bad"}],
            "has_more": False,
            "next_page": 2,
        }
        sync_env.svc.fetch_trace_detail.side_effect = [
            RuntimeError("temporary failure"),
            _pii_trace("lf-retry-bad", extra=f"{PII_FAIL_MARKER} x"),
        ]

        with capture_logs() as logs:
            sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_not_called()
        assert sync_env.svc.fetch_trace_detail.call_count == 2
        log = SyncLog.objects.get(connection=integration_connection)
        assert log.status == SyncStatus.FAILED
        assert "1 trace" in log.error_message
        integration_connection.refresh_from_db()
        assert "1 trace" in integration_connection.status_message
        assert integration_connection.last_synced_at == last_synced
        assert integration_connection.backfill_completed is True
        self._assert_one_failure_logged(logs, trace_id="lf-retry-bad", stage="retry")
        self._assert_no_value_recorded(logs, log, integration_connection)

    def test_scrub_failure_on_backfill_stores_nothing_and_logs_no_value(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """A backfilled trace that fails redaction is reported, not stored. It
        stays without spans, so the next run's backfill pass fetches it again:
        it does not mark the run failed or hold the window."""
        _pii_engines(monkeypatch, fail_on=PII_FAIL_MARKER)
        self._set_redaction(int_project, True)
        self._set_window(
            integration_connection, last_synced_at=None, backfill_completed=False
        )
        Trace.objects.create(project=int_project, external_id="lf-backfill-bad")
        sync_env.svc.fetch_trace_detail.return_value = _pii_trace(
            "lf-backfill-bad", extra=f"{PII_FAIL_MARKER} x"
        )

        with capture_logs() as logs:
            sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_not_called()
        log = SyncLog.objects.get(connection=integration_connection)
        assert log.status == SyncStatus.NO_NEW_DATA
        assert "1 trace" in log.error_message
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert "1 trace" in integration_connection.status_message
        assert integration_connection.last_synced_at is not None
        assert integration_connection.backfill_completed is True
        assert Trace.objects.filter(
            project=int_project, external_id="lf-backfill-bad"
        ).exists()
        self._assert_one_failure_logged(
            logs, trace_id="lf-backfill-bad", stage="backfill"
        )
        self._assert_no_value_recorded(logs, log, integration_connection)

    def test_scrub_failure_then_fetch_error_keeps_notice_and_window(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """A run that ends in an error after a trace failed redaction still
        reports that trace and keeps the sync time."""
        _pii_engines(monkeypatch, fail_on=PII_FAIL_MARKER)
        self._set_redaction(int_project, True)
        last_synced = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
        self._set_window(
            integration_connection, last_synced_at=last_synced, backfill_completed=True
        )
        self._serve(
            sync_env.svc,
            {
                "lf-bad-1": _pii_trace("lf-bad-1", extra=f"{PII_FAIL_MARKER} x"),
                "lf-good-1": _pii_trace("lf-good-1"),
            },
        )
        # Page 1 lists both traces and says there is more; page 2 fails.
        page_one = {**sync_env.svc.fetch_traces.return_value, "has_more": True}
        sync_env.svc.fetch_traces.side_effect = [
            page_one,
            RuntimeError("upstream unavailable"),
        ]

        with capture_logs() as logs:
            sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_called_once()
        log = SyncLog.objects.get(connection=integration_connection)
        assert log.status == SyncStatus.PARTIAL
        assert log.traces_fetched == 1
        assert "1 trace" in log.error_message
        assert "unexpected error" in log.error_message
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert "1 trace" in integration_connection.status_message
        assert integration_connection.last_synced_at == last_synced
        assert integration_connection.backfill_completed is True
        self._assert_one_failure_logged(logs, trace_id="lf-bad-1", stage="sync")
        self._assert_no_value_recorded(logs, log, integration_connection)

    def test_scrub_failure_on_every_run_moves_the_window_on_the_last_run(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """A trace that fails redaction on every attempt holds the window for a
        bounded number of runs; the last of them moves it on and skips it."""
        _pii_engines(monkeypatch, fail_on=PII_FAIL_MARKER)
        self._set_redaction(int_project, True)
        self._set_window(
            integration_connection, last_synced_at=None, backfill_completed=False
        )
        self._serve(
            sync_env.svc,
            {
                "lf-bad-1": _pii_trace("lf-bad-1", extra=f"{PII_FAIL_MARKER} x"),
                "lf-good-1": _pii_trace("lf-good-1"),
            },
        )

        for held_runs in range(1, _REDACTION_MAX_RUNS):
            sync_integration_connection(str(integration_connection.id))
            integration_connection.refresh_from_db()
            assert integration_connection.last_synced_at is None
            assert integration_connection.backfill_completed is False
            assert integration_connection.sync_cursor == {
                "redaction_held_runs": held_runs
            }
            assert "tries them again" in integration_connection.status_message

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.last_synced_at is not None
        assert integration_connection.backfill_completed is True
        assert integration_connection.sync_cursor == {}
        assert "1 trace" in integration_connection.status_message
        assert "are skipped" in integration_connection.status_message
        assert "tries them again" not in integration_connection.status_message
        logs = SyncLog.objects.filter(connection=integration_connection)
        assert logs.count() == _REDACTION_MAX_RUNS
        assert {log.status for log in logs} == {SyncStatus.PARTIAL}
        # Each run fetched the failed trace again; only the other one is stored.
        assert sync_env.svc.fetch_trace_detail.call_count == 2 * _REDACTION_MAX_RUNS
        assert sync_env.upsert.call_count == _REDACTION_MAX_RUNS
        for call in sync_env.upsert.call_args_list:
            assert call.kwargs["assembled_trace"]["id"] == "lf-good-1"

    def test_clean_run_after_a_held_run_moves_the_window_and_clears_the_count(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        _pii_engines(monkeypatch)
        self._set_redaction(int_project, True)
        last_synced = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
        self._set_window(
            integration_connection, last_synced_at=last_synced, backfill_completed=True
        )
        integration_connection.sync_cursor = {"redaction_held_runs": 1, "page": 3}
        integration_connection.save(update_fields=["sync_cursor"])
        self._serve(sync_env.svc, {"lf-pii-1": _pii_trace("lf-pii-1")})

        sync_integration_connection(str(integration_connection.id))

        integration_connection.refresh_from_db()
        assert integration_connection.last_synced_at > last_synced
        assert integration_connection.sync_cursor == {"page": 3}
        assert integration_connection.status_message == ""

    def test_engines_unavailable_fetches_nothing_and_keeps_the_window(
        self, sync_env, integration_connection, int_project
    ):
        """No trace is fetched, and the next run pulls the same time range."""
        pii_scrubber._INIT_FAILED = True
        self._set_redaction(int_project, True)
        integration_connection.backfill_completed = False
        integration_connection.save(update_fields=["backfill_completed"])
        self._serve(sync_env.svc, {"lf-pii-1": _pii_trace("lf-pii-1")})

        with capture_logs() as logs:
            sync_integration_connection(str(integration_connection.id))

        sync_env.svc.fetch_traces.assert_not_called()
        sync_env.svc.fetch_trace_detail.assert_not_called()
        sync_env.upsert.assert_not_called()
        log = SyncLog.objects.get(connection=integration_connection)
        assert log.status == SyncStatus.FAILED
        assert log.traces_fetched == 0
        assert "engines are unavailable" in log.error_message
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert integration_connection.last_synced_at is None
        assert integration_connection.backfill_completed is False
        assert "engines are unavailable" in integration_connection.status_message
        events = [e["event"] for e in logs]
        assert "langfuse_sync_pii_engines_unavailable" in events
        assert "sync_complete" not in events

    def test_settings_lookup_failure_redacts(
        self, monkeypatch, sync_env, integration_connection, int_project
    ):
        """The project flag is off: only the failed lookup turns redaction on."""
        _pii_engines(monkeypatch)
        self._set_redaction(int_project, False)

        def fail(*_args, **_kwargs):
            raise RuntimeError("settings unavailable")

        monkeypatch.setattr(langfuse_upsert, "get_pii_settings_for_projects", fail)
        self._serve(sync_env.svc, {"lf-pii-1": _pii_trace("lf-pii-1")})

        sync_integration_connection(str(integration_connection.id))

        sync_env.upsert.assert_called_once()
        _assert_redacted(sync_env.upsert.call_args.kwargs["assembled_trace"])


# ---------------------------------------------------------------------------
# _upsert_trace tests removed: function was replaced by
# tracer.utils.langfuse_upsert.upsert_langfuse_trace with a different
# signature. Those trace upsert flows are now exercised through
# sync_integration_connection tests above and tracer-level tests.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _retry_on_429
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestRetryOn429:
    @patch("time.sleep")
    def test_succeeds_after_retry(self, mock_sleep):
        mock_response = MagicMock()
        mock_response.status_code = 429

        call_count = 0

        def fn():
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise requests.exceptions.HTTPError(response=mock_response)
            return "ok"

        result = _retry_on_429(fn, max_retries=3)
        assert result == "ok"

    @patch("time.sleep")
    def test_exhausts_retries(self, mock_sleep):
        mock_response = MagicMock()
        mock_response.status_code = 429

        def fn():
            raise requests.exceptions.HTTPError(response=mock_response)

        with pytest.raises(requests.exceptions.HTTPError):
            _retry_on_429(fn, max_retries=2)

    @patch("time.sleep")
    def test_non_429_raises_immediately(self, mock_sleep):
        mock_response = MagicMock()
        mock_response.status_code = 500

        def fn():
            raise requests.exceptions.HTTPError(response=mock_response)

        with pytest.raises(requests.exceptions.HTTPError):
            _retry_on_429(fn, max_retries=3)
        mock_sleep.assert_not_called()

    @patch("time.sleep")
    def test_max_retries_zero_raises_on_first_429(self, mock_sleep):
        """max_retries=0 means no retries — first 429 raises immediately."""
        mock_response = MagicMock()
        mock_response.status_code = 429

        def fn():
            raise requests.exceptions.HTTPError(response=mock_response)

        with pytest.raises(requests.exceptions.HTTPError):
            _retry_on_429(fn, max_retries=0)
        mock_sleep.assert_not_called()

    def test_succeeds_immediately_no_retry_needed(self):
        """If fn succeeds on first call, no retries occur."""

        def fn():
            return "instant"

        result = _retry_on_429(fn, max_retries=3)
        assert result == "instant"

    @patch("time.sleep")
    def test_non_http_error_raises_immediately(self, mock_sleep):
        """Non-HTTP exceptions are not caught by retry logic."""

        def fn():
            raise ValueError("not an HTTP error")

        with pytest.raises(ValueError, match="not an HTTP error"):
            _retry_on_429(fn, max_retries=3)
        mock_sleep.assert_not_called()


# ---------------------------------------------------------------------------
# check_integration_error_alerts
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestCheckIntegrationErrorAlerts:
    @patch("integrations.temporal.activities._send_error_notification")
    def test_sends_email_for_old_error(self, mock_send, error_connection):
        # Use queryset.update() to bypass auto_now on updated_at
        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=None,
        )

        check_integration_error_alerts()

        mock_send.assert_called_once()

    @patch("integrations.temporal.activities._send_error_notification")
    def test_skips_recently_notified(self, mock_send, error_connection):
        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=datetime.now(UTC) - timedelta(hours=1),
        )

        check_integration_error_alerts()

        mock_send.assert_not_called()

    @patch("integrations.temporal.activities._send_error_notification")
    def test_skips_active_connections(self, mock_send, integration_connection):
        """Active connections are not included in error alerts."""
        check_integration_error_alerts()
        mock_send.assert_not_called()

    @patch("integrations.temporal.activities._send_error_notification")
    def test_skips_recently_errored(self, mock_send, error_connection):
        """Connections in error for less than 1 hour are not notified."""
        # updated_at is auto_now so it's "now" — less than 1 hour ago
        check_integration_error_alerts()
        mock_send.assert_not_called()

    @patch("integrations.temporal.activities._send_error_notification")
    def test_claims_before_sending(self, mock_send, error_connection):
        """The notified timestamp is written before the email goes out, so a
        run killed mid-send can't make the next run re-email the admins."""
        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=None,
        )
        seen = {}

        def record(conn, *_):
            seen["at_send"] = IntegrationConnection.no_workspace_objects.get(
                id=conn.id
            ).last_error_notified_at

        mock_send.side_effect = record

        check_integration_error_alerts()
        check_integration_error_alerts()  # a second run finds it claimed

        assert seen["at_send"] is not None
        mock_send.assert_called_once()

    @patch("integrations.temporal.activities._send_error_notification")
    def test_two_workers_holding_the_same_row_notify_once(
        self, mock_send, error_connection
    ):
        """Review round 2: a second worker that selected the connection before
        the first one claimed it must lose the claim, not re-email admins."""
        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=None,
        )
        manager = IntegrationConnection.no_workspace_objects
        real_filter = manager.filter
        stale = list(real_filter(id=error_connection.id))  # worker 2's read

        check_integration_error_alerts()  # worker 1 claims and sends

        def scan_returns_the_stale_copy(*args, **kwargs):
            if "status" in kwargs:  # the activity's eligibility scan
                return MagicMock(filter=MagicMock(return_value=stale))
            return real_filter(*args, **kwargs)

        with patch.object(manager, "filter", side_effect=scan_returns_the_stale_copy):
            check_integration_error_alerts()  # worker 2, holding the old row

        mock_send.assert_called_once()

    def test_admins_are_looked_up_once_per_connection(self, error_connection):
        """review-factory P3: the reachable admins are resolved once and
        handed to the sender, not looked up again for the send."""
        from django.core import mail

        from integrations.temporal import activities

        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=None,
        )
        mail.outbox = []
        with patch.object(
            activities, "_admin_emails", wraps=activities._admin_emails
        ) as lookups:
            check_integration_error_alerts()

        assert lookups.call_count == 1
        assert len(mail.outbox) == 1

    def test_error_emails_skip_removed_admins(
        self, error_connection, organization, user
    ):
        """An Owner or Admin whose membership was removed is not emailed; a
        current Admin and a legacy account with no row still are."""
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from integrations.temporal import activities
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        def make(email, role):
            return User.objects.create_user(
                email=email,
                password="testpassword123",
                name=email,
                organization=organization,
                organization_role=role,
            )

        current = make("current-admin@futureagi.com", OrganizationRoles.ADMIN)
        OrganizationMembership.all_objects.create(
            user=current,
            organization=organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
        )
        deactivated = make("deactivated-owner@futureagi.com", OrganizationRoles.OWNER)
        OrganizationMembership.all_objects.create(
            user=deactivated,
            organization=organization,
            role=OrganizationRoles.OWNER,
            level=Level.OWNER,
            is_active=False,
        )
        deleted = make("deleted-admin@futureagi.com", OrganizationRoles.ADMIN)
        OrganizationMembership.all_objects.create(
            user=deleted,
            organization=organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            is_active=False,
            deleted=True,
        )
        make("legacy-admin@futureagi.com", OrganizationRoles.ADMIN)

        emails = activities._admin_emails(error_connection)

        assert set(emails) == {
            user.email,
            "current-admin@futureagi.com",
            "legacy-admin@futureagi.com",
        }

    @patch("integrations.temporal.activities._send_error_notification")
    def test_failed_send_leaves_a_newer_claim_alone(self, mock_send, error_connection):
        """Review round 2: a slow run that fails after another run re-claimed
        the connection must not undo that newer claim."""
        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=None,
        )
        newer = datetime.now(UTC) + timedelta(minutes=5)

        def another_run_claims_then_this_send_fails(conn, *_):
            IntegrationConnection.no_workspace_objects.filter(id=conn.id).update(
                last_error_notified_at=newer
            )
            raise RuntimeError("nobody reached")

        mock_send.side_effect = another_run_claims_then_this_send_fails

        check_integration_error_alerts()

        error_connection.refresh_from_db()
        assert error_connection.last_error_notified_at == newer

    @patch("integrations.temporal.activities._send_error_notification")
    def test_no_reachable_admin_means_no_alert_and_no_claim(
        self, mock_send, error_connection, user
    ):
        """Owner decision: when every admin unsubscribed, the alert is left
        out of the run (not claimed), so it isn't marked as sent."""
        from tfc.utils import email_unsubscribe as eu

        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=None,
        )
        eu.set_subscribed(
            eu.Link(user.email.lower(), eu.INTEGRATION_ERRORS, None, str(user.pk)),
            False,
        )

        check_integration_error_alerts()

        mock_send.assert_not_called()
        error_connection.refresh_from_db()
        assert error_connection.last_error_notified_at is None

    @patch("integrations.temporal.activities._send_error_notification")
    def test_failed_send_releases_claim_for_retry(self, mock_send, error_connection):
        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=None,
        )
        mock_send.side_effect = RuntimeError("nobody reached")

        check_integration_error_alerts()

        error_connection.refresh_from_db()
        assert error_connection.last_error_notified_at is None

    @patch("integrations.temporal.activities._send_error_notification")
    def test_notification_exception_does_not_crash(self, mock_send, error_connection):
        """If _send_error_notification raises, alert loop continues."""
        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=None,
        )
        mock_send.side_effect = RuntimeError("SMTP down")

        # Should not raise
        check_integration_error_alerts()

    @patch("integrations.temporal.activities._send_error_notification")
    def test_overlapping_pass_sends_alert_once(self, mock_send, error_connection):
        """A pass that starts while an earlier one is still sending does not
        send the same alert again, and neither does the earlier pass."""
        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=None,
        )

        def send(connection):
            if mock_send.call_count == 1:
                # The next pass starts beside this one, mid-send.
                check_integration_error_alerts._original_func()

        mock_send.side_effect = send

        check_integration_error_alerts()

        assert mock_send.call_count == 1

    @patch("integrations.temporal.activities._send_error_notification")
    def test_failed_send_is_retried_by_next_pass(self, mock_send, error_connection):
        """A send that fails leaves the connection due, as before the claim."""
        IntegrationConnection.no_workspace_objects.filter(
            id=error_connection.id
        ).update(
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            last_error_notified_at=None,
        )
        mock_send.side_effect = RuntimeError("SMTP down")

        check_integration_error_alerts()

        error_connection.refresh_from_db()
        assert error_connection.last_error_notified_at is None

        mock_send.side_effect = None
        check_integration_error_alerts()

        assert mock_send.call_count == 2
        error_connection.refresh_from_db()
        assert error_connection.last_error_notified_at is not None
