"""Post-commit Django admin gateway notices and compensating-disable tracking."""

import json
from collections.abc import Callable
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
import structlog.testing
from django.contrib import admin as django_admin
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.utils import timezone

from agentcc.admin import AgentccAPIKeyAdmin
from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge, gateway_client

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_orphan_key_tracking() -> Any:
    cache.delete(auth_bridge.ORPHAN_GATEWAY_KEYS_CACHE_KEY)
    yield
    cache.delete(auth_bridge.ORPHAN_GATEWAY_KEYS_CACHE_KEY)


@contextmanager
def _mock_gateway_wire(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Any:
    """Route real ``GatewayClient`` HTTP requests through ``httpx.MockTransport``."""
    recorded: list[tuple[str, str, dict[str, Any] | None]] = []
    real_client = httpx.Client

    def wrapped_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append((request.method, request.url.path, body))
        return handler(request)

    transport = httpx.MockTransport(wrapped_handler)

    def client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    with patch.object(gateway_client.httpx, "Client", side_effect=client_factory):
        yield recorded


def _registered_key_admin() -> AgentccAPIKeyAdmin:
    model_admin = django_admin.site._registry[AgentccAPIKey]
    assert isinstance(model_admin, AgentccAPIKeyAdmin)
    return model_admin


def _create_key(
    organization: Any,
    workspace: Any,
    *,
    gateway_key_id: str,
    name: str = "admin-key",
    status: str = AgentccAPIKey.ACTIVE,
    key_hash: str = "",
) -> AgentccAPIKey:
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        gateway_key_id=gateway_key_id,
        name=name,
        owner="owner@example.com",
        status=status,
        key_prefix="sk-agentcc-adm",
        key_hash=key_hash,
        allowed_models=["gpt-4o"],
        allowed_providers=["openai"],
        metadata={"env": "staging"},
    )


def test_admin_save_active_key_notifies_gateway_only_after_commit(
    organization: Any,
    workspace: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    """Saving an active key in Django admin sends PUT /-/keys/{id} only after
    commit and strips reserved metadata keys while preserving org_id."""
    key = _create_key(organization, workspace, gateway_key_id="gw-admin-active")
    model_admin = _registered_key_admin()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "gw-admin-active", "status": "active"})

    with _mock_gateway_wire(handler) as recorded:
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            key.name = "updated-admin-key"
            key.owner = "new-owner@example.com"
            key.allowed_models = ["gpt-4.1"]
            key.allowed_providers = ["anthropic"]
            key.metadata = {
                "env": "prod",
                "org_id": "forged-org-id",
                "type": "internal",
            }
            model_admin.save_model(MagicMock(), key, form=None, change=True)
            # Must not notify the gateway before transaction commit.
            assert recorded == []

    assert len(callbacks) == 1
    assert len(recorded) == 1
    method, path, body = recorded[0]
    assert (method, path) == ("PUT", "/-/keys/gw-admin-active")
    assert body == {
        "name": "updated-admin-key",
        "owner": "new-owner@example.com",
        "models": ["gpt-4.1"],
        "providers": ["anthropic"],
        "allowed_ips": [],
        "metadata": {"env": "prod", "org_id": str(organization.id)},
    }


def test_admin_save_rolled_back_transaction_does_not_notify_gateway(
    organization: Any,
    workspace: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    """A rolled-back admin save discards its on_commit hook and sends nothing."""
    key = _create_key(organization, workspace, gateway_key_id="gw-admin-rollback")
    model_admin = _registered_key_admin()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok"})

    with _mock_gateway_wire(handler) as recorded:
        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(ValueError, match="rollback"):
                with transaction.atomic():
                    key.name = "should-not-commit"
                    model_admin.save_model(MagicMock(), key, form=None, change=True)
                    raise ValueError("rollback")

    assert recorded == []
    key.refresh_from_db()
    assert key.name == "admin-key"


@pytest.mark.parametrize(
    "state",
    ["revoked", "expired_status", "past_expires_at", "soft_deleted"],
)
def test_admin_save_inactive_or_deleted_key_revokes_on_gateway_after_commit(
    organization: Any,
    workspace: Any,
    django_capture_on_commit_callbacks: Any,
    state: str,
) -> None:
    """Revoking, expiring, or soft-deleting a key in Django admin sends
    DELETE /-/keys/{id} after commit."""
    gw_id = f"gw-admin-{state}"
    key = _create_key(organization, workspace, gateway_key_id=gw_id)
    model_admin = _registered_key_admin()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "revoked"})

    with _mock_gateway_wire(handler) as recorded:
        with django_capture_on_commit_callbacks(execute=True):
            if state == "revoked":
                key.status = AgentccAPIKey.REVOKED
            elif state == "expired_status":
                key.status = AgentccAPIKey.EXPIRED
            elif state == "past_expires_at":
                key.expires_at = timezone.now() - timedelta(minutes=5)
            else:
                key.deleted = True
            model_admin.save_model(MagicMock(), key, form=None, change=True)
            assert recorded == []

    assert recorded == [("DELETE", f"/-/keys/{gw_id}", None)]


def test_admin_save_imports_missing_active_key_on_gateway_404(
    organization: Any,
    workspace: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    """When PUT /-/keys/{id} returns 404 for an active key carrying a stored
    key_hash, the post-commit notice pushes the hashed payload to /-/keys/sync."""
    key_hash = "a" * 64
    key = AgentccAPIKey(
        organization=organization,
        workspace=workspace,
        gateway_key_id="gw-admin-new",
        name="created-in-admin",
        owner="staff@example.com",
        status=AgentccAPIKey.ACTIVE,
        key_prefix="sk-agentcc-new",
        key_hash=key_hash,
        allowed_models=["gpt-4o"],
        allowed_providers=["openai"],
        metadata={"team": "blocked-reserved", "env": "prod"},
    )
    model_admin = _registered_key_admin()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(404, json={"error": "key_not_found"})
        return httpx.Response(200, json={"received": 1, "loaded": 1})

    with _mock_gateway_wire(handler) as recorded:
        with django_capture_on_commit_callbacks(execute=True):
            model_admin.save_model(MagicMock(), key, form=None, change=False)
            assert recorded == []

    assert [entry[:2] for entry in recorded] == [
        ("PUT", "/-/keys/gw-admin-new"),
        ("POST", "/-/keys/sync"),
    ]
    sync_body = recorded[1][2]
    assert sync_body is not None
    assert len(sync_body["keys"]) == 1
    synced = sync_body["keys"][0]
    assert synced["id"] == "gw-admin-new"
    assert synced["key_hash"] == key_hash
    assert synced["metadata"] == {
        "env": "prod",
        "org_id": str(organization.id),
        "workspace_id": str(workspace.id),
    }
    assert "key" not in synced


def test_admin_save_gateway_id_change_revokes_old_and_updates_new(
    organization: Any,
    workspace: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    """Changing gateway_key_id in Django admin revokes the old gateway ID and
    updates the new gateway ID after commit."""
    key = _create_key(organization, workspace, gateway_key_id="gw-old-id")
    model_admin = _registered_key_admin()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok"})

    with _mock_gateway_wire(handler) as recorded:
        with django_capture_on_commit_callbacks(execute=True):
            key.gateway_key_id = "gw-new-id"
            model_admin.save_model(MagicMock(), key, form=None, change=True)
            assert recorded == []

    assert [entry[:2] for entry in recorded] == [
        ("DELETE", "/-/keys/gw-old-id"),
        ("PUT", "/-/keys/gw-new-id"),
    ]


def test_admin_delete_model_and_delete_queryset_revoke_after_commit(
    organization: Any,
    workspace: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    """Admin single-object delete and bulk queryset delete both revoke keys on
    the gateway only after commit (never on rollback)."""
    key_single = _create_key(organization, workspace, gateway_key_id="gw-del-single")
    key_bulk_a = _create_key(organization, workspace, gateway_key_id="gw-del-bulk-a")
    key_bulk_b = _create_key(organization, workspace, gateway_key_id="gw-del-bulk-b")
    model_admin = _registered_key_admin()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "revoked"})

    # Rolled-back delete_model sends no gateway notification.
    with _mock_gateway_wire(handler) as rolled_back:
        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(ValueError, match="rollback"):
                with transaction.atomic():
                    model_admin.delete_model(MagicMock(), key_single)
                    raise ValueError("rollback")
    assert rolled_back == []

    # Committed delete_model sends DELETE after commit.
    with _mock_gateway_wire(handler) as single_calls:
        with django_capture_on_commit_callbacks(execute=True):
            model_admin.delete_model(MagicMock(), key_single)
            assert single_calls == []
    assert single_calls == [("DELETE", "/-/keys/gw-del-single", None)]

    # Committed delete_queryset revokes all deleted keys after commit.
    qs = AgentccAPIKey.no_workspace_objects.filter(
        pk__in=[key_bulk_a.pk, key_bulk_b.pk]
    )
    with _mock_gateway_wire(handler) as bulk_calls:
        with django_capture_on_commit_callbacks(execute=True):
            model_admin.delete_queryset(MagicMock(), qs)
            assert bulk_calls == []
    assert {entry[:2] for entry in bulk_calls} == {
        ("DELETE", "/-/keys/gw-del-bulk-a"),
        ("DELETE", "/-/keys/gw-del-bulk-b"),
    }


def test_admin_save_gateway_failure_logs_key_id_only_without_crashing(
    organization: Any,
    workspace: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    """When the gateway rejects or drops the post-commit notice, the committed
    save stays intact and logs only the key ID (no upstream body or secrets)."""
    secret_body = "upstream-bearer-secret-987654"
    key = _create_key(
        organization,
        workspace,
        gateway_key_id="gw-admin-fail",
        key_hash="b" * 64,
    )
    model_admin = _registered_key_admin()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text=secret_body)

    with (
        _mock_gateway_wire(handler) as recorded,
        structlog.testing.capture_logs() as logs,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            key.name = "saved-even-when-gw-down"
            model_admin.save_model(MagicMock(), key, form=None, change=True)

    assert len(recorded) == 1
    key.refresh_from_db()
    assert key.name == "saved-even-when-gw-down"
    warnings = [log for log in logs if log["event"] == "gateway_key_notify_failed"]
    assert len(warnings) == 1
    assert set(warnings[0]) == {"event", "log_level", "key_id"}
    assert warnings[0]["key_id"] == "gw-admin-fail"
    assert secret_body not in str(logs)
    assert key.key_hash not in str(logs)


def test_provision_key_compensating_disable_retries_and_succeeds_without_tracking(
    organization: Any,
    user: Any,
) -> None:
    """A transient failure on the first compensating disable retries within the
    bound and leaves no orphan tracking or failure error when a retry succeeds."""
    raw_secret = "sk-agentcc-retry-secret-value-123456"
    delete_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal delete_attempts
        if request.method == "POST" and request.url.path == "/-/keys":
            return httpx.Response(
                201,
                json={
                    "id": "gw-retry-ok",
                    "key": raw_secret,
                    "key_prefix": "sk-agentcc-r",
                    "name": "retry-key",
                    "owner": "owner",
                    "status": "active",
                    "models": [],
                    "providers": [],
                },
            )
        delete_attempts += 1
        if delete_attempts == 1:
            return httpx.Response(503, text="temporary gateway error")
        return httpx.Response(200, json={"status": "revoked"})

    with (
        _mock_gateway_wire(handler) as recorded,
        patch.object(
            AgentccAPIKey.no_workspace_objects,
            "update_or_create",
            side_effect=DatabaseError("db write failed"),
        ),
        structlog.testing.capture_logs() as logs,
        pytest.raises(DatabaseError, match="db write failed"),
    ):
        auth_bridge.provision_key(
            name="retry-key",
            owner="owner",
            user=user,
            organization=organization,
        )

    assert delete_attempts == 2
    assert [entry[:2] for entry in recorded] == [
        ("POST", "/-/keys"),
        ("DELETE", "/-/keys/gw-retry-ok"),
        ("DELETE", "/-/keys/gw-retry-ok"),
    ]
    assert auth_bridge.pending_orphan_gateway_key_ids() == []
    assert not any(
        log["event"] == "provision_key_compensating_disable_failed" for log in logs
    )
    assert raw_secret not in str(logs)


def test_provision_key_compensating_disable_exhaustion_logs_key_id_and_tracks_orphan(
    organization: Any,
    user: Any,
) -> None:
    """When compensating disable still fails after bounded retries, provision_key
    logs ONLY the key ID (zero raw key, hash, prefix, metadata, or error text)
    and records the key ID on orphan-key tracking."""
    raw_secret = "sk-agentcc-topsecret-raw-material-xyz987"
    key_prefix = "sk-agentcc-top"
    upstream_secret_error = "gateway-internal-bearer-leak-do-not-log"
    delete_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal delete_attempts
        if request.method == "POST" and request.url.path == "/-/keys":
            return httpx.Response(
                201,
                json={
                    "id": "gw-orphan-99",
                    "key": raw_secret,
                    "key_prefix": key_prefix,
                    "name": "orphan-key",
                    "owner": "alice@example.com",
                    "status": "active",
                    "models": ["gpt-4o"],
                    "providers": ["openai"],
                },
            )
        delete_attempts += 1
        return httpx.Response(503, text=upstream_secret_error)

    with (
        _mock_gateway_wire(handler) as recorded,
        patch.object(
            AgentccAPIKey.no_workspace_objects,
            "update_or_create",
            side_effect=DatabaseError("local db down"),
        ),
        structlog.testing.capture_logs() as logs,
        pytest.raises(DatabaseError, match="local db down"),
    ):
        auth_bridge.provision_key(
            name="orphan-key",
            owner="alice@example.com",
            user=user,
            organization=organization,
            metadata={"customer_note": "sensitive-note-value"},
        )

    assert delete_attempts == auth_bridge.COMPENSATING_DISABLE_MAX_ATTEMPTS
    assert [entry[:2] for entry in recorded] == [
        ("POST", "/-/keys"),
        *[
            ("DELETE", "/-/keys/gw-orphan-99")
            for _ in range(auth_bridge.COMPENSATING_DISABLE_MAX_ATTEMPTS)
        ],
    ]

    error_logs = [
        log
        for log in logs
        if log["event"] == "provision_key_compensating_disable_failed"
    ]
    assert len(error_logs) == 1
    assert error_logs[0] == {
        "event": "provision_key_compensating_disable_failed",
        "log_level": "error",
        "key_id": "gw-orphan-99",
    }
    serialized_logs = str(logs)
    for forbidden in (
        raw_secret,
        key_prefix,
        upstream_secret_error,
        "sensitive-note-value",
        "alice@example.com",
    ):
        assert forbidden not in serialized_logs

    assert auth_bridge.pending_orphan_gateway_key_ids() == ["gw-orphan-99"]
    raw_cached = cache.get(auth_bridge.ORPHAN_GATEWAY_KEYS_CACHE_KEY)
    assert raw_cached == ["gw-orphan-99"]
    assert raw_secret not in str(raw_cached)


def test_sync_keys_revokes_tracked_orphan_key_instead_of_adopting_it(
    organization: Any,
    user: Any,
) -> None:
    """A tracked orphan key is never adopted as an active local key by sync_keys;
    sync_keys revokes it on the gateway and clears tracking only on success."""

    # Step 1: Produce a real tracked orphan key via provision_key exhaustion.
    def fail_create_db_and_revoke(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/-/keys":
            return httpx.Response(
                201,
                json={
                    "id": "gw-orphan-sync",
                    "key": "sk-agentcc-orphan-sync-secret",
                    "key_prefix": "sk-agentcc-o",
                    "name": "orphan-sync-key",
                    "owner": "owner",
                    "status": "active",
                    "models": [],
                    "providers": [],
                },
            )
        return httpx.Response(503, text="gateway down")

    with (
        _mock_gateway_wire(fail_create_db_and_revoke),
        patch.object(
            AgentccAPIKey.no_workspace_objects,
            "update_or_create",
            side_effect=DatabaseError("db failed"),
        ),
        pytest.raises(DatabaseError),
    ):
        auth_bridge.provision_key(
            name="orphan-sync-key",
            user=user,
            organization=organization,
        )

    assert auth_bridge.pending_orphan_gateway_key_ids() == ["gw-orphan-sync"]

    # Step 2: While gateway DELETE still fails, sync_keys must NOT adopt the
    # orphan key and must keep it tracked.
    def sync_while_revoke_fails(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/-/keys":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "gw-orphan-sync",
                            "key_prefix": "sk-agentcc-o",
                            "name": "orphan-sync-key",
                            "owner": "owner",
                            "status": "active",
                            "source": "sync",
                            "metadata": {"org_id": str(organization.id)},
                        }
                    ]
                },
            )
        return httpx.Response(503, text="still down")

    with _mock_gateway_wire(sync_while_revoke_fails) as first_sync:
        synced_count = auth_bridge.sync_keys(org=organization)

    assert synced_count == 0
    assert ("DELETE", "/-/keys/gw-orphan-sync", None) in first_sync
    assert not AgentccAPIKey.no_workspace_objects.filter(
        gateway_key_id="gw-orphan-sync"
    ).exists()
    assert auth_bridge.pending_orphan_gateway_key_ids() == ["gw-orphan-sync"]

    # Step 3: Once gateway DELETE succeeds, sync_keys revokes the orphan key,
    # clears tracking, and still creates no local key row.
    def sync_when_revoke_succeeds(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/-/keys":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "gw-orphan-sync",
                            "key_prefix": "sk-agentcc-o",
                            "name": "orphan-sync-key",
                            "owner": "owner",
                            "status": "active",
                            "source": "sync",
                            "metadata": {"org_id": str(organization.id)},
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"status": "revoked"})

    with _mock_gateway_wire(sync_when_revoke_succeeds) as second_sync:
        synced_count = auth_bridge.sync_keys(org=organization)

    assert synced_count == 0
    assert ("DELETE", "/-/keys/gw-orphan-sync", None) in second_sync
    assert not AgentccAPIKey.no_workspace_objects.filter(
        gateway_key_id="gw-orphan-sync"
    ).exists()
    assert auth_bridge.pending_orphan_gateway_key_ids() == []
