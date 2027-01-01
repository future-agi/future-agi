"""
Unit tests for WebSocket notification utility.

Tests cover:
- notify_simulation_update: Redis pub/sub publishing for simulation grid updates
- Thread-safe Redis client initialization
- Organization-scoped channel naming
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from simulate.utils.websocket_notifications import notify_simulation_update


@pytest.mark.unit
class TestNotifySimulationUpdate:
    """Tests for notify_simulation_update function."""

    @patch("simulate.utils.websocket_notifications._get_redis")
    def test_publishes_to_org_scoped_channel(self, mock_get_redis):
        """Should publish to 'simulation_updates:{org_id}:{run_test_id}' channel."""
        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis

        notify_simulation_update(
            organization_id="org-123",
            run_test_id="run-456",
            test_execution_id="exec-789",
        )

        mock_redis.publish.assert_called_once()
        channel, message = mock_redis.publish.call_args[0]
        assert channel == "simulation_updates:org-123:run-456"

    @patch("simulate.utils.websocket_notifications._get_redis")
    def test_message_format(self, mock_get_redis):
        """Should publish a JSON message with type and data fields."""
        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis

        notify_simulation_update(
            organization_id="org-123",
            run_test_id="run-456",
            test_execution_id="exec-789",
        )

        _, message = mock_redis.publish.call_args[0]
        parsed = json.loads(message)

        assert parsed["type"] == "simulation_update"
        assert parsed["data"]["run_test_id"] == "run-456"
        assert parsed["data"]["test_execution_id"] == "exec-789"

    @patch("simulate.utils.websocket_notifications._get_redis")
    def test_optional_test_execution_id(self, mock_get_redis):
        """Should handle None test_execution_id gracefully."""
        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis

        notify_simulation_update(
            organization_id="org-123",
            run_test_id="run-456",
        )

        _, message = mock_redis.publish.call_args[0]
        parsed = json.loads(message)

        assert parsed["data"]["test_execution_id"] is None

    @patch("simulate.utils.websocket_notifications._get_redis")
    def test_handles_redis_error_gracefully(self, mock_get_redis):
        """Should not raise when Redis publish fails."""
        mock_redis = MagicMock()
        mock_redis.publish.side_effect = ConnectionError("Redis down")
        mock_get_redis.return_value = mock_redis

        # Should not raise
        notify_simulation_update(
            organization_id="org-123",
            run_test_id="run-456",
        )

    @patch("simulate.utils.websocket_notifications._get_redis")
    def test_converts_ids_to_strings(self, mock_get_redis):
        """Should convert UUID-like ids to strings in the message."""
        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis

        import uuid

        run_id = uuid.uuid4()
        exec_id = uuid.uuid4()

        notify_simulation_update(
            organization_id="org-123",
            run_test_id=run_id,
            test_execution_id=exec_id,
        )

        _, message = mock_redis.publish.call_args[0]
        parsed = json.loads(message)

        assert parsed["data"]["run_test_id"] == str(run_id)
        assert parsed["data"]["test_execution_id"] == str(exec_id)


@pytest.mark.unit
class TestEpochWebsocketNotifications:
    """Tests for Channel-layer Epoch notification helpers."""

    @patch("simulate.utils.websocket_notifications.get_channel_layer")
    def test_notify_epoch_update_publishes_to_org_group(self, mock_get_layer):
        import uuid
        from unittest.mock import AsyncMock

        from simulate.utils.websocket_notifications import notify_epoch_update

        layer = MagicMock()
        layer.group_send = AsyncMock()
        mock_get_layer.return_value = layer

        fix_id = uuid.uuid4()
        env_id = uuid.uuid4()
        ws_id = uuid.uuid4()

        notify_epoch_update(
            fix_run_id=fix_id,
            organization_id="org-1",
            environment_id=env_id,
            workspace_id=ws_id,
            event="state_changed",
            state="running",
            stage="reproduce",
            step="reproduce",
            queue={"position": 1, "ahead": 0, "reason": "platform_capacity"},
            eval_grading=None,
        )

        expected_event = {
            "type": "epoch_update",
            "payload": {
                "type": "epoch_update",
                "data": {
                    "event": "state_changed",
                    "fix_run_id": str(fix_id),
                    "environment_id": str(env_id),
                    "workspace_id": str(ws_id),
                    "state": "running",
                    "stage": "reproduce",
                    "step": "reproduce",
                    "queue": {
                        "position": 1,
                        "ahead": 0,
                        "reason": "platform_capacity",
                    },
                    "eval_grading": None,
                },
            },
        }
        assert layer.group_send.await_count == 2
        layer.group_send.assert_any_await(
            f"epoch_updates_org-1_env_{env_id}", expected_event
        )
        layer.group_send.assert_any_await("epoch_updates_org-1", expected_event)

    @patch("simulate.utils.websocket_notifications.get_channel_layer")
    def test_notify_epoch_update_fails_open_on_channel_error(self, mock_get_layer):
        from unittest.mock import AsyncMock

        from simulate.utils.websocket_notifications import notify_epoch_update

        layer = MagicMock()
        layer.group_send = AsyncMock(side_effect=ConnectionError("channels down"))
        mock_get_layer.return_value = layer

        # Must fail open without raising
        notify_epoch_update(
            fix_run_id="fix-1",
            organization_id="org-1",
            environment_id="env-1",
            event="created",
            state="queued",
        )

    @patch("simulate.utils.websocket_notifications.get_channel_layer")
    def test_notify_epoch_update_handles_none_channel_layer(self, mock_get_layer):
        from simulate.utils.websocket_notifications import notify_epoch_update

        mock_get_layer.return_value = None
        notify_epoch_update(
            fix_run_id="fix-1",
            organization_id="org-1",
            environment_id="env-1",
            event="created",
            state="queued",
        )

    @patch("simulate.utils.websocket_notifications.get_channel_layer")
    @patch("simulate.utils.websocket_notifications._get_redis")
    def test_notify_epoch_queue_changed_debounces_per_org(
        self, mock_get_redis, mock_get_layer
    ):
        from unittest.mock import AsyncMock

        from simulate.utils.websocket_notifications import notify_epoch_queue_changed

        mock_redis = MagicMock()
        mock_redis.set.side_effect = [True, False]
        mock_get_redis.return_value = mock_redis

        layer = MagicMock()
        layer.group_send = AsyncMock()
        mock_get_layer.return_value = layer

        notify_epoch_queue_changed(
            organization_id="org-1", affected_fix_run_ids=["f1", "f2", "f1"]
        )
        notify_epoch_queue_changed(
            organization_id="org-1", affected_fix_run_ids=["f1", "f2"]
        )

        mock_redis.set.assert_any_call("ws:epoch_q:org-1", "1", nx=True, ex=3)
        assert mock_redis.set.call_count == 2
        layer.group_send.assert_awaited_once_with(
            "epoch_updates_org-1",
            {
                "type": "epoch_queue_changed",
                "payload": {
                    "type": "epoch_queue_changed",
                    "data": {
                        "workspace_id": None,
                        "affected_fix_run_ids": ["f1", "f2"],
                    },
                },
            },
        )

        mock_redis.set.side_effect = [True]
        layer.group_send.reset_mock()
        notify_epoch_queue_changed(
            organization_id="org-1",
            workspace_id="ws-1",
            affected_fix_run_ids=["f3"],
        )
        layer.group_send.assert_awaited_once_with(
            "epoch_updates_org-1",
            {
                "type": "epoch_queue_changed",
                "payload": {
                    "type": "epoch_queue_changed",
                    "data": {
                        "workspace_id": "ws-1",
                        "affected_fix_run_ids": ["f3"],
                    },
                },
            },
        )

    @patch("simulate.utils.websocket_notifications.get_channel_layer")
    @patch("simulate.utils.websocket_notifications._get_redis")
    def test_notify_epoch_queue_changed_fails_open_on_redis_error(
        self, mock_get_redis, mock_get_layer
    ):
        from unittest.mock import AsyncMock

        from simulate.utils.websocket_notifications import notify_epoch_queue_changed

        mock_redis = MagicMock()
        mock_redis.set.side_effect = ConnectionError("redis down")
        mock_get_redis.return_value = mock_redis

        layer = MagicMock()
        layer.group_send = AsyncMock()
        mock_get_layer.return_value = layer

        notify_epoch_queue_changed(organization_id="org-1", affected_fix_run_ids=["f1"])

        layer.group_send.assert_awaited_once()

    @patch("simulate.utils.websocket_notifications.get_channel_layer")
    def test_notify_issue_epoch_update_publishes_and_fails_open(self, mock_get_layer):
        from unittest.mock import AsyncMock

        from simulate.utils.websocket_notifications import notify_issue_epoch_update

        layer = MagicMock()
        layer.group_send = AsyncMock()
        mock_get_layer.return_value = layer

        notify_issue_epoch_update(
            job_id="job-1",
            organization_id="org-1",
            environment_id="env-1",
            workspace_id="ws-1",
            fix_run_id="fix-1",
        )
        expected_issue_event = {
            "type": "issue_epoch_update",
            "payload": {
                "type": "issue_epoch_update",
                "data": {
                    "job_id": "job-1",
                    "environment_id": "env-1",
                    "workspace_id": "ws-1",
                    "fix_run_id": "fix-1",
                },
            },
        }
        assert layer.group_send.await_count == 2
        layer.group_send.assert_any_await(
            "epoch_updates_org-1_env_env-1", expected_issue_event
        )
        layer.group_send.assert_any_await("epoch_updates_org-1", expected_issue_event)

        layer.group_send = AsyncMock(side_effect=RuntimeError("boom"))
        notify_issue_epoch_update(
            job_id="job-1",
            organization_id="org-1",
            environment_id="env-1",
        )


@pytest.mark.unit
class TestEnvironmentWebsocketNotifications:
    """Tests for Channel-layer Environment status notification helpers."""

    @patch(
        "simulate.utils.websocket_notifications._environment_agent_id",
        return_value=None,
    )
    @patch("simulate.utils.websocket_notifications.get_channel_layer")
    def test_notify_environment_update_publishes_to_workspace_group_only(
        self, mock_get_layer, _mock_agent_id
    ):
        import uuid
        from unittest.mock import AsyncMock

        from simulate.utils.websocket_notifications import (
            EnvironmentUpdateResource,
            notify_environment_update,
        )

        layer = MagicMock()
        layer.group_send = AsyncMock()
        mock_get_layer.return_value = layer

        env_id = uuid.uuid4()
        ws_id = uuid.uuid4()

        notify_environment_update(
            organization_id="org-1",
            workspace_id=ws_id,
            resource=EnvironmentUpdateResource.HARNESS_JOB,
            environment_id=env_id,
            job_id=env_id,
            state="running",
            stage="authoring",
        )

        layer.group_send.assert_awaited_once_with(
            f"env_updates_org-1_{ws_id}",
            {
                "type": "environment_update",
                "payload": {
                    "type": "environment_update",
                    "data": {
                        "resource": "harness_job",
                        "organization_id": "org-1",
                        "workspace_id": str(ws_id),
                        "environment_id": str(env_id),
                        "job_id": str(env_id),
                        "state": "running",
                        "stage": "authoring",
                    },
                },
            },
        )

    @patch(
        "simulate.utils.websocket_notifications._environment_agent_id",
        return_value=None,
    )
    @patch("simulate.utils.websocket_notifications.get_channel_layer")
    def test_notify_environment_update_null_workspace_publishes_to_org_group_only(
        self, mock_get_layer, _mock_agent_id
    ):
        from unittest.mock import AsyncMock

        from simulate.utils.websocket_notifications import (
            EnvironmentUpdateResource,
            notify_environment_update,
        )

        layer = MagicMock()
        layer.group_send = AsyncMock()
        mock_get_layer.return_value = layer

        notify_environment_update(
            organization_id="org-1",
            workspace_id=None,
            resource=EnvironmentUpdateResource.HARNESS_JOB,
            environment_id="env-1",
            state="completed",
        )

        layer.group_send.assert_awaited_once()
        assert layer.group_send.await_args.args[0] == "env_updates_org-1"
        payload = layer.group_send.await_args.args[1]["payload"]
        assert payload["data"]["workspace_id"] is None

    @patch("simulate.utils.websocket_notifications.get_channel_layer")
    def test_notify_environment_update_fails_open(self, mock_get_layer):
        from unittest.mock import AsyncMock

        from simulate.utils.websocket_notifications import (
            EnvironmentUpdateResource,
            notify_environment_update,
        )

        layer = MagicMock()
        layer.group_send = AsyncMock(side_effect=ConnectionError("channels down"))
        mock_get_layer.return_value = layer

        notify_environment_update(
            organization_id="org-1",
            workspace_id="ws-1",
            resource=EnvironmentUpdateResource.SIMULATION_RUN,
            test_execution_id="exec-1",
            state="completed",
        )

        mock_get_layer.return_value = None
        notify_environment_update(
            organization_id="org-1",
            workspace_id="ws-1",
            resource=EnvironmentUpdateResource.SIMULATION_RUN,
            test_execution_id="exec-1",
            state="completed",
        )

    @patch("simulate.utils.websocket_notifications.get_channel_layer")
    @patch("simulate.utils.websocket_notifications._get_redis")
    def test_notify_simulation_update_publishes_environment_event_when_requested(
        self, mock_get_redis, mock_get_layer
    ):
        from unittest.mock import AsyncMock

        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis
        layer = MagicMock()
        layer.group_send = AsyncMock()
        mock_get_layer.return_value = layer

        notify_simulation_update(
            organization_id="org-1",
            run_test_id="rt-1",
            test_execution_id="exec-1",
            workspace_id="ws-1",
            call_execution_id="call-1",
            status="evaluating",
            publish_environment=True,
        )

        mock_redis.publish.assert_called_once()
        layer.group_send.assert_awaited_once_with(
            "env_updates_org-1_ws-1",
            {
                "type": "environment_update",
                "payload": {
                    "type": "environment_update",
                    "data": {
                        "resource": "simulation_run",
                        "organization_id": "org-1",
                        "workspace_id": "ws-1",
                        "run_test_id": "rt-1",
                        "test_execution_id": "exec-1",
                        "call_execution_id": "call-1",
                        "state": "evaluating",
                    },
                },
            },
        )


@pytest.mark.unit
class TestRedisClientConfig:
    """Tests for fail-fast Redis notification client configuration."""

    def test_get_redis_uses_short_fail_fast_timeouts_without_retry(self):
        import simulate.utils.websocket_notifications as wn

        original = wn._redis_client
        wn._redis_client = None
        try:
            mock_client = MagicMock()
            with (
                patch.object(wn.settings, "REDIS_URL", "redis://localhost:6379/0"),
                patch.object(
                    wn.redis, "from_url", return_value=mock_client
                ) as mock_from_url,
            ):
                client = wn._get_redis()
                assert client is mock_client
                mock_from_url.assert_called_once_with(
                    "redis://localhost:6379/0",
                    socket_connect_timeout=1.0,
                    socket_timeout=1.0,
                    retry_on_timeout=False,
                )
        finally:
            wn._redis_client = original

    @patch("simulate.utils.websocket_notifications._get_redis")
    def test_notify_simulation_update_fails_open_on_redis_timeout(self, mock_get_redis):
        mock_redis = MagicMock()
        mock_redis.publish.side_effect = TimeoutError("Redis timed out")
        mock_get_redis.return_value = mock_redis

        notify_simulation_update(
            organization_id="org-123",
            run_test_id="run-456",
            test_execution_id="exec-789",
        )
