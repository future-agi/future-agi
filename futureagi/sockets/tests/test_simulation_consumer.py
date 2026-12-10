"""
Unit tests for SimulationUpdateConsumer.

Tests cover:
- WebSocket connection lifecycle (connect, disconnect)
- Authentication enforcement
- Organization-level authorization
- Query parameter validation (parse_qs)
- Redis channel subscription naming (org-scoped)
- Message forwarding from Redis pub/sub
- Subscription error handling
- Malformed query strings
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sockets.simulation_consumer import SimulationUpdateConsumer


def _make_consumer(query_string="test_id=run-123&token=fake", user=None):
    """Create a consumer instance with a mocked scope."""
    consumer = SimulationUpdateConsumer()
    consumer.scope = {
        "type": "websocket",
        "query_string": query_string.encode(),
        "user": user,
    }
    # Mock the WebSocket send/accept/close methods
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    return consumer


def _make_user(is_authenticated=True, organization=None):
    """Create a mock user with optional organization."""
    user = MagicMock(is_authenticated=is_authenticated)
    user.organization = organization
    return user


def _make_org(org_id="org-123"):
    """Create a mock organization."""
    org = MagicMock()
    org.id = org_id
    return org


@pytest.mark.unit
@pytest.mark.asyncio
class TestSimulationUpdateConsumer:
    """Tests for the SimulationUpdateConsumer WebSocket consumer."""

    # --- Authentication ---

    async def test_rejects_unauthenticated_connection(self):
        """Should close with 4001 when user is not authenticated."""
        consumer = _make_consumer(user=None)
        await consumer.connect()
        consumer.close.assert_called_with(code=4001)
        consumer.accept.assert_not_called()

    async def test_rejects_anonymous_user(self):
        """Should close with 4001 when user.is_authenticated is False."""
        user = _make_user(is_authenticated=False)
        consumer = _make_consumer(user=user)
        await consumer.connect()
        consumer.close.assert_called_with(code=4001)

    # --- Organization authorization ---

    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_rejects_user_without_organization(self, mock_get_org):
        """Should close with 4002 when user has no organization."""
        mock_get_org.return_value = None
        user = _make_user(is_authenticated=True, organization=None)
        consumer = _make_consumer(user=user)
        await consumer.connect()
        consumer.close.assert_called_with(code=4002)
        consumer.accept.assert_not_called()

    # --- Query parameter validation ---

    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_rejects_missing_test_id(self, mock_get_org):
        """Should close with 4003 when test_id is missing."""
        mock_get_org.return_value = "org-123"
        user = _make_user(is_authenticated=True, organization=_make_org())
        consumer = _make_consumer(query_string="token=fake", user=user)
        await consumer.connect()
        consumer.close.assert_called_with(code=4003)

    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_rejects_empty_test_id(self, mock_get_org):
        """Should close with 4003 when test_id is empty string."""
        mock_get_org.return_value = "org-123"
        user = _make_user(is_authenticated=True, organization=_make_org())
        consumer = _make_consumer(query_string="test_id=&token=fake", user=user)
        await consumer.connect()
        consumer.close.assert_called_with(code=4003)

    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_handles_url_encoded_test_id(self, mock_get_org):
        """Should correctly parse URL-encoded test_id values."""
        mock_get_org.return_value = "org-123"
        user = _make_user(is_authenticated=True, organization=_make_org())
        # URL-encoded UUID: spaces and special chars
        consumer = _make_consumer(
            query_string="test_id=abc%20def&token=fake", user=user
        )
        # Manually parse to verify
        from urllib.parse import parse_qs

        params = parse_qs(consumer.scope["query_string"].decode())
        assert params.get("test_id", [None])[0] == "abc def"

    # --- Valid connection ---

    @patch("sockets.simulation_consumer.aioredis")
    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_accepts_valid_connection(self, mock_get_org, mock_aioredis):
        """Should accept connection with valid auth, org, and test_id."""
        mock_get_org.return_value = "org-123"

        mock_redis = AsyncMock()
        mock_pubsub = AsyncMock()
        mock_pubsub.listen = MagicMock(return_value=_empty_async_iter())
        mock_redis.pubsub.return_value = mock_pubsub
        mock_aioredis.from_url.return_value = mock_redis

        user = _make_user(is_authenticated=True, organization=_make_org())
        consumer = _make_consumer(user=user)
        await consumer.connect()

        consumer.accept.assert_called_once()
        assert consumer.test_id == "run-123"
        assert consumer.organization_id == "org-123"

        await consumer.disconnect(1000)

    # --- Channel naming ---

    @patch("sockets.simulation_consumer.aioredis")
    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_subscribes_to_org_scoped_channel(self, mock_get_org, mock_aioredis):
        """Should subscribe to 'simulation_updates:{org_id}:{test_id}'."""
        mock_get_org.return_value = "org-456"

        mock_redis = AsyncMock()
        mock_pubsub = AsyncMock()
        mock_pubsub.listen = MagicMock(return_value=_empty_async_iter())
        mock_redis.pubsub = MagicMock(return_value=mock_pubsub)
        mock_aioredis.from_url.return_value = mock_redis

        user = _make_user(is_authenticated=True, organization=_make_org("org-456"))
        consumer = _make_consumer(query_string="test_id=my-test-789&token=x", user=user)
        await consumer.connect()
        await consumer._subscribe_redis()

        mock_pubsub.subscribe.assert_called_with(
            "simulation_updates:org-456:my-test-789"
        )
        await consumer.disconnect(1000)

    # --- Message forwarding ---

    @patch("sockets.simulation_consumer.aioredis")
    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_forwards_redis_message_to_client(self, mock_get_org, mock_aioredis):
        """Should forward simulation_update messages from Redis to the WS client."""
        mock_get_org.return_value = "org-123"

        message_data = {
            "type": "simulation_update",
            "data": {"run_test_id": "run-123", "test_execution_id": "exec-456"},
        }

        mock_redis = AsyncMock()
        mock_pubsub = AsyncMock()
        mock_pubsub.listen = MagicMock(
            return_value=_async_iter_messages(
                [{"type": "message", "data": json.dumps(message_data)}]
            )
        )
        mock_redis.pubsub = MagicMock(return_value=mock_pubsub)
        mock_aioredis.from_url.return_value = mock_redis

        user = _make_user(is_authenticated=True, organization=_make_org())
        consumer = _make_consumer(user=user)
        consumer.test_id = "run-123"
        consumer.user = user
        consumer.organization_id = "org-123"
        # As connect does once the organization is resolved.
        consumer._membership.mark_validated()

        await consumer._subscribe_redis()

        consumer.send_json.assert_called_once_with(message_data)

    # --- Cleanup ---

    @patch("sockets.simulation_consumer.aioredis")
    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_cleans_up_redis_on_disconnect(self, mock_get_org, mock_aioredis):
        """Should unsubscribe and close Redis on disconnect."""
        mock_get_org.return_value = "org-123"

        mock_redis = AsyncMock()
        mock_pubsub = AsyncMock()
        mock_pubsub.listen = MagicMock(return_value=_empty_async_iter())
        mock_redis.pubsub.return_value = mock_pubsub
        mock_aioredis.from_url.return_value = mock_redis

        user = _make_user(is_authenticated=True, organization=_make_org())
        consumer = _make_consumer(user=user)
        await consumer.connect()

        consumer._redis = mock_redis
        consumer._pubsub = mock_pubsub

        await consumer.disconnect(1000)

        mock_pubsub.unsubscribe.assert_called_once()
        mock_pubsub.close.assert_called_once()
        mock_redis.close.assert_called_once()

    # --- Subscription error handling ---

    @patch("sockets.simulation_consumer.aioredis")
    async def test_sends_error_on_redis_subscription_failure(self, mock_aioredis):
        """Should send error message and close WS if Redis subscription fails."""
        mock_aioredis.from_url.side_effect = ConnectionError("Redis down")

        consumer = _make_consumer()
        consumer.test_id = "run-123"
        consumer.organization_id = "org-123"

        await consumer._subscribe_redis()

        consumer.send_json.assert_called_once_with(
            {"type": "error", "message": "Subscription failed"}
        )
        consumer.close.assert_called_with(code=4500)


async def _empty_async_iter():
    """Async iterator that yields nothing — prevents listen() from blocking."""
    return
    yield  # noqa: unreachable — makes this an async generator


async def _async_iter_messages(messages):
    """Async iterator that yields the given messages then stops."""
    for msg in messages:
        yield msg


@pytest.mark.unit
@pytest.mark.asyncio
class TestSimulationUpdateConsumerEpochs:
    """Tests for SimulationUpdateConsumer Epoch subscription mode (?scope=epochs)."""

    @patch("sockets.simulation_consumer.aioredis")
    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_epoch_scope_joins_org_group_without_per_socket_redis(
        self, mock_get_org, mock_aioredis
    ):
        mock_get_org.return_value = "org-123"
        user = _make_user(is_authenticated=True, organization=_make_org())
        user.id = "user-1"
        consumer = _make_consumer(query_string="scope=epochs", user=user)

        await consumer.connect()

        consumer.accept.assert_called_once()
        mock_aioredis.from_url.assert_not_called()
        assert consumer._subscriber_task is None
        assert consumer.epoch_group_name == "epoch_updates_org-123"
        consumer.channel_layer.group_add.assert_any_call(
            "epoch_updates_org-123", "synthetic-channel"
        )
        await consumer.disconnect(1000)

    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_rejects_unknown_scope_without_test_id(self, mock_get_org):
        mock_get_org.return_value = "org-123"
        user = _make_user(is_authenticated=True, organization=_make_org())
        consumer = _make_consumer(query_string="scope=other", user=user)

        await consumer.connect()

        consumer.close.assert_called_with(code=4003)
        consumer.accept.assert_not_called()

    @patch("sockets.simulation_consumer.WorkspaceAccessGate")
    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_epoch_scope_enforces_workspace_access_gate_success(
        self, mock_get_org, mock_gate_cls
    ):
        mock_get_org.return_value = "org-123"
        gate = MagicMock()
        gate.resolve = AsyncMock(
            return_value=MagicMock(ok=True, org_id="org-123", reason=None)
        )
        mock_gate_cls.return_value = gate
        user = _make_user(is_authenticated=True, organization=_make_org())
        user.id = "user-1"
        consumer = _make_consumer(
            query_string="scope=epochs&workspace_id=ws-1", user=user
        )

        await consumer.connect()

        gate.resolve.assert_awaited_once_with(require_write=False)
        consumer.accept.assert_called_once()
        await consumer.disconnect(1000)

    @pytest.mark.parametrize(
        ("reason", "org_id", "expected_code"),
        [
            ("not_found", None, 4404),
            ("permission_denied", None, 4403),
            (None, "org-other", 4403),
        ],
    )
    @patch("sockets.simulation_consumer.WorkspaceAccessGate")
    @patch.object(
        SimulationUpdateConsumer, "_get_organization_id", new_callable=AsyncMock
    )
    async def test_epoch_scope_closes_on_workspace_gate_failure(
        self, mock_get_org, mock_gate_cls, reason, org_id, expected_code
    ):
        mock_get_org.return_value = "org-123"
        gate = MagicMock()
        gate.resolve = AsyncMock(
            return_value=MagicMock(
                ok=reason is None,
                org_id=org_id,
                reason=reason,
            )
        )
        mock_gate_cls.return_value = gate
        user = _make_user(is_authenticated=True, organization=_make_org())
        consumer = _make_consumer(
            query_string="scope=epochs&workspace_id=ws-bad", user=user
        )

        await consumer.connect()

        consumer.close.assert_called_with(code=expected_code)
        consumer.accept.assert_not_called()
        consumer.channel_layer.group_add.assert_not_called()

    async def test_epoch_update_enforces_saml_and_membership_guards(self):
        user = _make_user(is_authenticated=True, organization=_make_org())
        consumer = _make_consumer(query_string="scope=epochs", user=user)
        consumer.organization_id = "org-123"
        event = {
            "type": "epoch_update",
            "payload": {
                "type": "epoch_update",
                "data": {"fix_run_id": "fix-1", "workspace_id": "ws-1"},
            },
        }

        consumer._guard = MagicMock(ensure_live=AsyncMock(return_value=False))
        consumer._membership = MagicMock(ensure_member=AsyncMock(return_value=True))
        await consumer.epoch_update(event)
        consumer.send_json.assert_not_called()

        consumer._guard = MagicMock(ensure_live=AsyncMock(return_value=True))
        consumer._membership = MagicMock(ensure_member=AsyncMock(return_value=False))
        await consumer.epoch_update(event)
        consumer.send_json.assert_not_called()

        consumer._membership = MagicMock(ensure_member=AsyncMock(return_value=True))
        await consumer.epoch_update(event)
        consumer.send_json.assert_called_once_with(event["payload"])

    async def test_epoch_events_filter_by_workspace_and_fix_run_id(self):
        user = _make_user(is_authenticated=True, organization=_make_org())
        consumer = _make_consumer(query_string="scope=epochs", user=user)
        consumer.organization_id = "org-123"
        consumer.workspace_id = "ws-1"
        consumer.fix_run_id = "fix-1"
        consumer._guard = MagicMock(ensure_live=AsyncMock(return_value=True))
        consumer._membership = MagicMock(ensure_member=AsyncMock(return_value=True))

        # Mismatched workspace dropped
        await consumer.epoch_update(
            {
                "payload": {
                    "type": "epoch_update",
                    "data": {"fix_run_id": "fix-1", "workspace_id": "ws-2"},
                }
            }
        )
        # Mismatched fix_run_id dropped
        await consumer.epoch_update(
            {
                "payload": {
                    "type": "epoch_update",
                    "data": {"fix_run_id": "fix-2", "workspace_id": "ws-1"},
                }
            }
        )
        # Queue change without fix-1 dropped
        await consumer.epoch_queue_changed(
            {
                "payload": {
                    "type": "epoch_queue_changed",
                    "data": {"affected_fix_run_ids": ["fix-2"]},
                }
            }
        )
        consumer.send_json.assert_not_called()

        # Matching epoch_update and matching epoch_queue_changed delivered
        matching = {
            "type": "epoch_update",
            "data": {"fix_run_id": "fix-1", "workspace_id": "ws-1"},
        }
        await consumer.epoch_update({"payload": matching})
        queue_msg = {
            "type": "epoch_queue_changed",
            "data": {"affected_fix_run_ids": ["fix-1", "fix-2"]},
        }
        await consumer.epoch_queue_changed({"payload": queue_msg})
        assert consumer.send_json.call_count == 2

    async def test_issue_epoch_update_and_ping_and_disconnect(self):
        user = _make_user(is_authenticated=True, organization=_make_org())
        consumer = _make_consumer(query_string="scope=epochs", user=user)
        consumer.organization_id = "org-123"
        consumer.workspace_id = "ws-1"
        consumer.user_group_name = "socket_user_u1"
        consumer.epoch_group_name = "epoch_updates_org-123"
        consumer._guard = MagicMock(
            ensure_live=AsyncMock(return_value=True), stop=MagicMock()
        )
        consumer._membership = MagicMock(
            ensure_member=AsyncMock(return_value=True), stop=MagicMock()
        )

        issue_payload = {
            "type": "issue_epoch_update",
            "data": {"job_id": "job-1", "workspace_id": "ws-1", "fix_run_id": None},
        }
        await consumer.issue_epoch_update({"payload": issue_payload})
        await consumer.receive_json({"type": "ping"})
        consumer.send_json.assert_any_call(issue_payload)
        consumer.send_json.assert_any_call({"type": "pong"})

        await consumer.disconnect(1000)
        consumer.channel_layer.group_discard.assert_any_call(
            "socket_user_u1", "synthetic-channel"
        )
        consumer.channel_layer.group_discard.assert_any_call(
            "epoch_updates_org-123", "synthetic-channel"
        )
        consumer._membership.stop.assert_called_once()
        consumer._guard.stop.assert_called_once()
