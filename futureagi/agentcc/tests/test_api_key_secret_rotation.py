"""Gateway API key secret rotation (TH-14033).

A rotation replaces only the key's secret: the ID, name, budget, models,
providers, limits and metadata stay. The old secret keeps working for a grace
period, the new one is returned once, and every event is audited without a
secret in it.
"""

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.audit_log import AuditAction, AuditLog
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.services import auth_bridge
from agentcc.services.auth_bridge import (
    SecretRotationRefused,
    _is_same_key,
    _previous_secret_payload,
    end_previous_secret,
    expire_previous_secrets,
    gateway_key_payload,
    rotate_key_secret,
)
from agentcc.services.gateway_client import GatewayClientError
from tfc.middleware.workspace_context import clear_workspace_context

API_KEYS_URL = "/agentcc/api-keys/"
OLD_RAW = "sk-agentcc-" + "a" * 48
OLD_HASH = hashlib.sha256(OLD_RAW.encode()).hexdigest()


def _sha(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


# --- Payload helpers (no database) -------------------------------------------


def test_payload_carries_no_rotation_fields_for_a_key_never_rotated():
    key = SimpleNamespace(previous_key_hash="", previous_key_expires_at=None)
    assert _previous_secret_payload(key) == {}


def test_payload_carries_the_previous_secret_and_its_expiry_during_grace():
    expires = timezone.now() + timedelta(hours=24)
    key = SimpleNamespace(previous_key_hash=OLD_HASH, previous_key_expires_at=expires)
    assert _previous_secret_payload(key) == {
        "previous_key_hash": OLD_HASH,
        "previous_key_expires_at": expires.isoformat(),
    }


def test_payload_after_the_grace_ended_marks_the_rotation_without_a_hash():
    ended = timezone.now()
    key = SimpleNamespace(previous_key_hash="", previous_key_expires_at=ended)
    assert _previous_secret_payload(key) == {
        "previous_key_expires_at": ended.isoformat()
    }


def test_a_gateway_still_holding_the_previous_secret_is_the_same_key():
    local = SimpleNamespace(
        key_hash=_sha("new"),
        previous_key_hash=_sha("old"),
        key_prefix="sk-agentcc-n...",
        previous_key_prefix="sk-agentcc-o...",
    )
    assert _is_same_key(local, key_hash=_sha("old"))
    assert _is_same_key(local, key_prefix="sk-agentcc-o...")
    assert not _is_same_key(local, key_hash=_sha("someone-else"))
    assert not _is_same_key(local, key_prefix="sk-agentcc-x...")


def test_grace_periods_offered():
    assert set(auth_bridge.SECRET_ROTATION_GRACE_PERIODS) == {
        "none",
        "1h",
        "24h",
        "7d",
        "30d",
    }
    assert auth_bridge.DEFAULT_SECRET_ROTATION_GRACE == "24h"


def test_a_rotated_secret_shows_a_prefix_that_tells_it_apart():
    raw_key, key_prefix, key_hash = auth_bridge._generate_gateway_secret()
    # "sk-agentcc-" plus six hex characters, within key_prefix's 20.
    assert key_prefix == raw_key[:17] + "..."
    assert len(key_prefix) == 20
    assert key_hash == _sha(raw_key)


def test_a_rotated_secret_never_reuses_the_prefix_it_must_avoid():
    tokens = iter(["0" * 48, "0" * 48, "1" * 48])
    with patch.object(auth_bridge.secrets, "token_hex", lambda _n: next(tokens)):
        _, key_prefix, _ = auth_bridge._generate_gateway_secret(
            {"sk-agentcc-000000..."}
        )
    assert key_prefix == "sk-agentcc-111111..."


@pytest.mark.parametrize(
    "failure",
    [
        GatewayClientError("down", status_code=503),
        ConnectionError("connection reset"),
        ValueError("Expecting value: line 1 column 1 (char 0)"),
    ],
)
def test_any_push_failure_after_the_commit_is_reported_as_gateway_failed(failure):
    client = MagicMock()
    client.import_keys.side_effect = failure
    key = SimpleNamespace(gateway_key_id="key_rotating")
    with patch.object(auth_bridge, "gateway_key_payload", return_value={}):
        assert auth_bridge._push_rotated_key(client, key) is False


# --- Service ------------------------------------------------------------------


def _make_key(organization, **overrides):
    clear_workspace_context()
    fields = {
        "gateway_key_id": f"key_{uuid.uuid4().hex[:12]}",
        "key_prefix": OLD_RAW[:12] + "...",
        "key_hash": OLD_HASH,
        "name": "billing-service",
        "owner": "ops",
        "status": AgentccAPIKey.ACTIVE,
        "allowed_models": ["gpt-4o"],
        "allowed_providers": ["openai"],
        "metadata": {"rate_limit_rpm": "60", "budget_limit": "25"},
        "organization": organization,
    }
    fields.update(overrides)
    return AgentccAPIKey.no_workspace_objects.create(**fields)


def _gateway():
    client = MagicMock()
    client.import_keys.return_value = {"received": 1, "loaded": 1}
    return client


@pytest.mark.django_db
def test_rotation_changes_only_the_secret(organization):
    key = _make_key(organization, expires_at=timezone.now() + timedelta(days=90))
    before = {
        field: getattr(key, field)
        for field in (
            "id",
            "gateway_key_id",
            "name",
            "owner",
            "allowed_models",
            "allowed_providers",
            "metadata",
            "metadata_enforcement",
            "expires_at",
            "project_id",
            "organization_id",
        )
    }
    gateway = _gateway()
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        rotated, raw_key, gateway_failed = rotate_key_secret(key, grace="24h")

    rotated.refresh_from_db()
    assert gateway_failed is False
    assert raw_key.startswith("sk-agentcc-") and len(raw_key) == len(OLD_RAW)
    assert raw_key != OLD_RAW
    assert rotated.key_hash == _sha(raw_key)
    assert rotated.key_prefix == raw_key[:17] + "..."
    assert rotated.previous_key_hash == OLD_HASH
    assert rotated.previous_key_prefix == OLD_RAW[:12] + "..."
    assert rotated.secret_rotated_at is not None
    assert rotated.previous_key_expires_at - rotated.secret_rotated_at == timedelta(
        hours=24
    )
    assert rotated.previous_secret_active()
    for field, value in before.items():
        assert getattr(rotated, field) == value, field
    # The raw secret is stored nowhere.
    stored = json.dumps(
        list(AgentccAPIKey.no_workspace_objects.filter(pk=key.pk).values()),
        default=str,
    )
    assert raw_key not in stored

    # The gateway gets the same key ID with both hashes, never a raw secret.
    (payload,) = gateway.import_keys.call_args.args[0]
    assert payload["id"] == key.gateway_key_id
    assert payload["key_hash"] == _sha(raw_key)
    assert payload["previous_key_hash"] == OLD_HASH
    assert payload["previous_key_expires_at"] == (
        rotated.previous_key_expires_at.isoformat()
    )
    assert raw_key not in json.dumps(payload)


@pytest.mark.django_db
def test_rotation_with_no_grace_drops_the_old_secret_at_once(organization):
    key = _make_key(organization)
    gateway = _gateway()
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        rotated, _, _ = rotate_key_secret(key, grace="none")
    rotated.refresh_from_db()
    assert rotated.previous_key_hash == ""
    assert not rotated.previous_secret_active()
    (payload,) = gateway.import_keys.call_args.args[0]
    assert "previous_key_hash" not in payload
    assert payload["previous_key_expires_at"]


@pytest.mark.django_db
def test_rotating_twice_keeps_only_the_two_newest_secrets(organization):
    key = _make_key(organization)
    with patch.object(auth_bridge, "get_gateway_client", return_value=_gateway()):
        _, second_raw, _ = rotate_key_secret(key, grace="7d")
        rotated, third_raw, _ = rotate_key_secret(key, grace="24h")
    rotated.refresh_from_db()
    assert rotated.key_hash == _sha(third_raw)
    assert rotated.previous_key_hash == _sha(second_raw)
    assert OLD_HASH not in {rotated.key_hash, rotated.previous_key_hash}


@pytest.mark.django_db
def test_rotation_is_stored_when_the_gateway_is_unreachable(organization):
    key = _make_key(organization)
    gateway = _gateway()
    gateway.import_keys.side_effect = GatewayClientError("down", status_code=503)
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        rotated, raw_key, gateway_failed = rotate_key_secret(key)
    rotated.refresh_from_db()
    assert gateway_failed is True
    assert rotated.key_hash == _sha(raw_key)
    assert rotated.previous_key_hash == OLD_HASH
    # The gateway's next key list pull serves the same state.
    assert gateway_key_payload(rotated)["previous_key_hash"] == OLD_HASH


@pytest.mark.django_db
@pytest.mark.parametrize(
    "overrides",
    [
        {"status": AgentccAPIKey.REVOKED},
        {"expires_at": timezone.now() - timedelta(minutes=1)},
    ],
)
def test_only_an_active_key_is_rotated(organization, overrides):
    key = _make_key(organization, **overrides)
    gateway = _gateway()
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        with pytest.raises(SecretRotationRefused):
            rotate_key_secret(key)
    key.refresh_from_db()
    assert key.key_hash == OLD_HASH
    gateway.import_keys.assert_not_called()


@pytest.mark.django_db
def test_end_grace_period_now(organization):
    key = _make_key(organization)
    gateway = _gateway()
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        rotate_key_secret(key, grace="30d")
        ended, gateway_failed = end_previous_secret(key)
    ended.refresh_from_db()
    assert gateway_failed is False
    assert ended.previous_key_hash == ""
    assert not ended.previous_secret_active()
    (payload,) = gateway.import_keys.call_args.args[0]
    assert "previous_key_hash" not in payload
    assert (
        payload["previous_key_expires_at"] == ended.previous_key_expires_at.isoformat()
    )

    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        with pytest.raises(SecretRotationRefused):
            end_previous_secret(key)


@pytest.mark.django_db
def test_expired_grace_periods_are_closed_and_audited_once(organization):
    key = _make_key(
        organization,
        key_hash=_sha("current"),
        previous_key_hash=OLD_HASH,
        previous_key_prefix="sk-agentcc-a...",
        previous_key_expires_at=timezone.now() - timedelta(seconds=1),
        secret_rotated_at=timezone.now() - timedelta(hours=1),
    )
    live = _make_key(
        organization,
        key_hash=_sha("live"),
        previous_key_hash=_sha("live-old"),
        previous_key_expires_at=timezone.now() + timedelta(hours=1),
    )

    assert expire_previous_secrets() == 1
    assert expire_previous_secrets() == 0

    key.refresh_from_db()
    live.refresh_from_db()
    assert key.previous_key_hash == ""
    assert live.previous_key_hash == _sha("live-old")
    entries = AuditLog.objects.filter(
        target_id=key.id, action=AuditAction.GATEWAY_KEY_SECRET_GRACE_EXPIRED
    )
    assert entries.count() == 1
    entry = entries.get()
    assert entry.actor_id is None
    assert entry.metadata["gateway_key_id"] == key.gateway_key_id
    assert entry.metadata["previous_key_expires_at"]
    blob = json.dumps([entry.changes, entry.metadata], default=str)
    assert OLD_HASH not in blob and _sha("current") not in blob


@pytest.mark.django_db
def test_sync_pushes_a_rotation_the_gateway_missed(organization):
    key = _make_key(organization)
    with patch.object(auth_bridge, "get_gateway_client", return_value=_gateway()):
        rotated, _, _ = rotate_key_secret(key)
    gateway = _gateway()
    gateway.list_keys.return_value = {
        "data": [
            {
                "id": key.gateway_key_id,
                "source": "sync",
                "status": "active",
                "key_prefix": OLD_RAW[:12] + "...",
                "metadata": {"org_id": str(organization.id)},
            }
        ]
    }
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        auth_bridge.sync_keys(org=organization)
    (payload,) = gateway.import_keys.call_args.args[0]
    rotated.refresh_from_db()
    assert payload["id"] == key.gateway_key_id
    assert payload["key_hash"] == rotated.key_hash
    assert payload["previous_key_hash"] == OLD_HASH


@pytest.mark.django_db
def test_sync_pushes_a_rotated_key_even_when_the_prefixes_match(organization):
    """A display prefix cannot tell two secrets apart: every rotated key is
    pushed again on sync, whatever prefix the gateway reports."""
    key = _make_key(organization)
    with patch.object(auth_bridge, "get_gateway_client", return_value=_gateway()):
        rotated, _, _ = rotate_key_secret(key)
    gateway = _gateway()
    gateway.list_keys.return_value = {
        "data": [
            {
                "id": key.gateway_key_id,
                "source": "sync",
                "status": "active",
                "key_prefix": rotated.key_prefix,
                "metadata": {"org_id": str(organization.id)},
            }
        ]
    }
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        auth_bridge.sync_keys(org=organization)
    (payload,) = gateway.import_keys.call_args.args[0]
    assert payload["key_hash"] == rotated.key_hash


@pytest.mark.django_db
def test_sync_does_not_push_a_key_never_rotated(organization):
    key = _make_key(organization)
    gateway = _gateway()
    gateway.list_keys.return_value = {
        "data": [
            {
                "id": key.gateway_key_id,
                "source": "sync",
                "status": "active",
                "key_prefix": key.key_prefix,
                "metadata": {"org_id": str(organization.id)},
            }
        ]
    }
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        auth_bridge.sync_keys(org=organization)
    gateway.import_keys.assert_not_called()


# --- API ----------------------------------------------------------------------


def _audit_blob(key):
    return json.dumps(
        list(AuditLog.objects.filter(target_id=key.id).values("changes", "metadata")),
        default=str,
    )


@pytest.mark.django_db
def test_rotate_secret_endpoint_returns_the_secret_once_and_audits(
    auth_client, organization, user
):
    key = _make_key(user.organization)
    gateway = _gateway()
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        resp = auth_client.post(
            f"{API_KEYS_URL}{key.id}/rotate-secret/",
            {"grace_period": "24h"},
            format="json",
        )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    result = resp.json()["result"]
    raw_key = result["key"]
    assert result["id"] == str(key.id)
    assert result["gateway_key_id"] == key.gateway_key_id
    assert result["grace_period"] == "24h"
    assert result["previous_secret_active"] is True
    assert result["previous_key_expires_at"]
    assert "previous_key_hash" not in result and "key_hash" not in result
    assert "warning" not in result

    detail = auth_client.get(f"{API_KEYS_URL}{key.id}/").json()["result"]
    assert "key" not in detail
    assert raw_key not in json.dumps(detail)

    entry = AuditLog.objects.get(
        target_id=key.id, action=AuditAction.GATEWAY_KEY_SECRET_ROTATED
    )
    assert entry.actor_id == user.id
    assert entry.metadata["actor_type"] == "user"
    assert entry.metadata["grace_period"] == "24h"
    # The audit log stores isoformat ("+00:00") and the API renders "Z": the
    # same instant in two spellings.
    assert datetime.fromisoformat(
        entry.changes["previous_key_expires_at"]
    ) == datetime.fromisoformat(result["previous_key_expires_at"])
    blob = _audit_blob(key)
    key.refresh_from_db()
    assert raw_key not in blob
    assert key.key_hash not in blob and OLD_HASH not in blob


@pytest.mark.django_db
def test_rotate_secret_defaults_to_a_24_hour_grace_period(auth_client, user):
    key = _make_key(user.organization)
    with patch.object(auth_bridge, "get_gateway_client", return_value=_gateway()):
        resp = auth_client.post(f"{API_KEYS_URL}{key.id}/rotate-secret/")
    assert resp.status_code == status.HTTP_200_OK, resp.content
    key.refresh_from_db()
    assert key.previous_key_expires_at - key.secret_rotated_at == timedelta(hours=24)


@pytest.mark.django_db
def test_rotate_secret_refuses_an_unknown_grace_period(auth_client, user):
    key = _make_key(user.organization)
    resp = auth_client.post(
        f"{API_KEYS_URL}{key.id}/rotate-secret/", {"grace_period": "1y"}, format="json"
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    key.refresh_from_db()
    assert key.key_hash == OLD_HASH


@pytest.mark.django_db
def test_rotate_secret_warns_when_the_gateway_is_unreachable(auth_client, user):
    key = _make_key(user.organization)
    gateway = _gateway()
    gateway.import_keys.side_effect = GatewayClientError("down", status_code=503)
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        resp = auth_client.post(f"{API_KEYS_URL}{key.id}/rotate-secret/")
    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert "next sync" in resp.json()["result"]["warning"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "failure",
    [ConnectionError("connection reset"), ValueError("not JSON")],
)
def test_rotate_secret_returns_the_secret_whatever_the_push_failure(
    auth_client, user, failure
):
    """After the commit, the secret is never lost to a 400."""
    key = _make_key(user.organization)
    gateway = _gateway()
    gateway.import_keys.side_effect = failure
    with patch.object(auth_bridge, "get_gateway_client", return_value=gateway):
        resp = auth_client.post(f"{API_KEYS_URL}{key.id}/rotate-secret/")
    assert resp.status_code == status.HTTP_200_OK, resp.content
    result = resp.json()["result"]
    key.refresh_from_db()
    assert _sha(result["key"]) == key.key_hash
    assert "next sync" in result["warning"]


@pytest.mark.django_db
def test_rotate_secret_returns_the_secret_when_the_audit_fails(auth_client, user):
    from agentcc.views.api_key import AgentccAPIKeyViewSet

    key = _make_key(user.organization)
    with (
        patch.object(auth_bridge, "get_gateway_client", return_value=_gateway()),
        patch.object(
            AgentccAPIKeyViewSet,
            "_audit_secret_event",
            side_effect=RuntimeError("audit store down"),
        ),
    ):
        resp = auth_client.post(f"{API_KEYS_URL}{key.id}/rotate-secret/")
    assert resp.status_code == status.HTTP_200_OK, resp.content
    key.refresh_from_db()
    assert _sha(resp.json()["result"]["key"]) == key.key_hash


@pytest.mark.django_db
def test_detail_of_a_key_never_rotated_has_no_previous_secret_use(auth_client, user):
    key = _make_key(user.organization)
    detail = auth_client.get(f"{API_KEYS_URL}{key.id}/").json()["result"]
    assert detail["previous_secret_last_used_at"] is None
    assert detail["previous_secret_request_count"] is None


@pytest.mark.django_db
def test_end_grace_period_endpoint(auth_client, user):
    key = _make_key(user.organization)
    with patch.object(auth_bridge, "get_gateway_client", return_value=_gateway()):
        auth_client.post(f"{API_KEYS_URL}{key.id}/rotate-secret/")
        resp = auth_client.post(f"{API_KEYS_URL}{key.id}/end-grace-period/")
        again = auth_client.post(f"{API_KEYS_URL}{key.id}/end-grace-period/")
    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert resp.json()["result"]["previous_secret_active"] is False
    assert again.status_code == status.HTTP_400_BAD_REQUEST
    assert (
        AuditLog.objects.filter(
            target_id=key.id, action=AuditAction.GATEWAY_KEY_SECRET_GRACE_ENDED
        ).count()
        == 1
    )


@pytest.mark.django_db
def test_detail_shows_the_previous_secret_last_use_from_request_logs(auth_client, user):
    key = _make_key(user.organization)
    with patch.object(auth_bridge, "get_gateway_client", return_value=_gateway()):
        auth_client.post(f"{API_KEYS_URL}{key.id}/rotate-secret/")
    key.refresh_from_db()
    clear_workspace_context()
    after = key.secret_rotated_at + timedelta(minutes=5)
    rows = [
        # Before the rotation: not counted.
        (key.secret_rotated_at - timedelta(minutes=1), "previous"),
        (key.secret_rotated_at + timedelta(minutes=1), "previous"),
        (after, "previous"),
        (after + timedelta(minutes=1), "current"),
    ]
    for started_at, slot in rows:
        AgentccRequestLog.no_workspace_objects.create(
            organization=user.organization,
            request_id=f"req-{uuid.uuid4().hex[:10]}",
            api_key_id=key.gateway_key_id,
            started_at=started_at,
            metadata={"auth_key_slot": slot},
        )

    detail = auth_client.get(f"{API_KEYS_URL}{key.id}/").json()["result"]
    assert detail["previous_secret_request_count"] == 2
    assert detail["previous_secret_last_used_at"] == after.isoformat()
    assert detail["previous_key_prefix"] == OLD_RAW[:12] + "..."


@pytest.mark.django_db
def test_detail_reports_unknown_previous_secret_usage_when_log_storage_off(
    auth_client, user
):
    from agentcc.models import AgentccOrgConfig

    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        privacy={"gateway_log_storage_mode": "off"},
    )
    key = _make_key(user.organization)
    with patch.object(auth_bridge, "get_gateway_client", return_value=_gateway()):
        auth_client.post(f"{API_KEYS_URL}{key.id}/rotate-secret/")

    detail = auth_client.get(f"{API_KEYS_URL}{key.id}/").json()["result"]
    assert detail["previous_secret_active"] is True
    assert detail["previous_secret_request_count"] is None
    assert detail["previous_secret_last_used_at"] is None


@pytest.mark.django_db
@patch("agentcc.views.api_key.auth_bridge")
def test_a_viewer_cannot_rotate_or_end_a_grace_period(
    mock_bridge, organization, workspace
):
    """A Viewer can neither rotate a secret nor end a grace period."""
    from agentcc.tests.test_api_key_writer_permissions import _make_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles
    from tfc.permissions.utils import VIEWER_READ_ONLY_CODE
    from tfc.tests.sign_in import password_sign_in

    actor = _make_user(
        organization,
        org_level=Level.VIEWER,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        workspace=workspace,
        ws_level=Level.WORKSPACE_MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    key = _make_key(organization)
    client = password_sign_in(actor, workspace)

    for path in ("rotate-secret", "end-grace-period", "revoke"):
        resp = client.post(f"{API_KEYS_URL}{key.id}/{path}/")
        assert resp.status_code == status.HTTP_403_FORBIDDEN, (path, resp.content)
        assert resp.json()["code"] == VIEWER_READ_ONLY_CODE

    mock_bridge.rotate_key_secret.assert_not_called()
    mock_bridge.end_previous_secret.assert_not_called()
    key.refresh_from_db()
    assert key.key_hash == OLD_HASH


def test_display_key_prefix_preserves_six_random_chars_after_scheme():
    gw_raw = "sk-agentcc-abcdef1234567890abcdef1234567890"
    gw_prefix = auth_bridge.display_key_prefix(gw_raw)
    assert gw_prefix == "sk-agentcc-abcdef..."
    assert len(gw_prefix) == 20

    pk_raw = "pk-987654fedcba987654fedcba"
    pk_prefix = auth_bridge.display_key_prefix(pk_raw)
    assert pk_prefix == "pk-987654..."
    assert len(pk_prefix) <= 20

    assert auth_bridge.display_key_prefix("") == ""


@pytest.mark.django_db
def test_provision_key_stores_identifiable_prefix_from_raw_key(organization, user):
    raw_secret = "sk-agentcc-1a2b3c4d5e6f78901234567890abcdef1234567890abcdef"
    client = MagicMock()
    client.create_key.return_value = {
        "id": f"key_{uuid.uuid4().hex[:12]}",
        "key": raw_secret,
        "key_prefix": raw_secret[:12] + "...",
        "models": [],
        "providers": [],
    }
    with patch.object(auth_bridge, "get_gateway_client", return_value=client):
        api_key, returned_raw = auth_bridge.provision_key(
            name="prefix-check-key",
            owner=user.email,
            user=user,
            organization=organization,
        )

    assert returned_raw == raw_secret
    assert api_key.key_prefix == "sk-agentcc-1a2b3c..."
    assert len(api_key.key_prefix) == 20


@pytest.mark.django_db
def test_detail_reports_unknown_previous_secret_usage_when_log_storage_off(
    auth_client, user
):
    from agentcc.models import AgentccOrgConfig

    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        privacy={"gateway_log_storage_mode": "off"},
    )
    key = _make_key(user.organization)
    with patch.object(auth_bridge, "get_gateway_client", return_value=_gateway()):
        auth_client.post(f"{API_KEYS_URL}{key.id}/rotate-secret/")

    detail = auth_client.get(f"{API_KEYS_URL}{key.id}/").json()["result"]
    assert detail["previous_secret_active"] is True
    assert detail["previous_secret_request_count"] is None
    assert detail["previous_secret_last_used_at"] is None
