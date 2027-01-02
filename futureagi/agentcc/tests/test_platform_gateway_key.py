"""Tests for org-bound platform gateway keys, HMAC sync, UI hiding, and zero double charge."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings

from accounts.models import Organization
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.services import auth_bridge, log_ingestion
from agentcc.services.key_metadata import (
    PLATFORM_BYOK_RELAY,
    platform_byok_marker,
    platform_byok_relay,
    platform_key_metadata,
)
from agentcc.services.platform_key import (
    _ORG_RULE_REFUSAL_REASONS,
    PROVIDER_HINT_HEADER,
    PROVIDER_KEY_HEADER,
    build_platform_gateway_headers,
    extract_plain_provider_key,
    get_or_provision_org_platform_key,
    is_gateway_policy_refusal,
    is_org_rule_refusal,
)
from agentcc.views.api_key import AgentccAPIKeyViewSet


@pytest.mark.django_db
@override_settings(
    SECRET_KEY="test-secret-for-platform-key-hmac",
    INTEGRATION_ENCRYPTION_KEY="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
)
def test_org_platform_key_provisions_once_encrypted_and_isolated():
    org_a = Organization.objects.create(name="Org Platform A")
    org_b = Organization.objects.create(name="Org Platform B")

    minted = []

    class FakeGatewayClient:
        def create_key(self, **kwargs):
            idx = len(minted) + 1
            minted.append(kwargs)
            return {
                "id": f"gw-plat-{idx}",
                "key": f"sk-agentcc-plat-raw-{idx}-0123456789abcdef",
                "key_prefix": f"sk-agentcc-p{idx}",
                "models": [],
                "providers": [],
            }

        def revoke_key(self, key_id):
            return None

    fake = FakeGatewayClient()
    with patch("agentcc.services.auth_bridge.get_gateway_client", return_value=fake):
        key_a1, raw_a1 = get_or_provision_org_platform_key(org_a)
        key_a2, raw_a2 = get_or_provision_org_platform_key(org_a.id)
        key_b, raw_b = get_or_provision_org_platform_key(org_b)

    assert key_a1.id == key_a2.id
    assert raw_a1 == raw_a2 == "sk-agentcc-plat-raw-1-0123456789abcdef"
    assert key_a1.is_platform_key is True
    assert key_a1.encrypted_raw_key is not None
    # Raw key must be encrypted at rest, never stored plaintext in the binary blob.
    assert raw_a1.encode("utf-8") not in bytes(key_a1.encrypted_raw_key)

    # Org isolation: distinct keys with distinct org_id metadata.
    assert key_b.id != key_a1.id
    assert raw_b == "sk-agentcc-plat-raw-2-0123456789abcdef"
    assert len(minted) == 2
    assert minted[0]["metadata"]["org_id"] == str(org_a.id)
    assert minted[0]["metadata"][PLATFORM_BYOK_RELAY] == "true"
    assert minted[1]["metadata"]["org_id"] == str(org_b.id)
    assert minted[1]["metadata"][PLATFORM_BYOK_RELAY] == "true"

    # HMAC marker is stored locally and verified on sync.
    assert platform_byok_relay(key_a1.metadata, key_a1.gateway_key_id) is True
    assert platform_byok_relay(key_a1.metadata, key_b.gateway_key_id) is False
    sync_payload = auth_bridge.gateway_key_payload(key_a1)
    assert sync_payload["metadata"]["org_id"] == str(org_a.id)
    assert sync_payload["metadata"][PLATFORM_BYOK_RELAY] == "true"

    # A forged user key cannot obtain auth_platform_byok even if its metadata claims it.
    forged_user_key = AgentccAPIKey.no_workspace_objects.create(
        organization=org_a,
        gateway_key_id="gw-user-forged",
        key_prefix="sk-user",
        key_hash="a" * 64,
        name="Forged User Key",
        is_platform_key=False,
        metadata={
            PLATFORM_BYOK_RELAY: platform_byok_marker("gw-user-forged"),
            "org_id": str(org_b.id),
        },
    )
    user_sync = auth_bridge.gateway_key_payload(forged_user_key)
    assert PLATFORM_BYOK_RELAY not in user_sync["metadata"]
    assert user_sync["metadata"]["org_id"] == str(org_a.id)

    # User-facing API key viewset hides platform internal keys.
    view = AgentccAPIKeyViewSet()
    view.request = SimpleNamespace(
        organization=org_a,
        workspace=None,
        user=SimpleNamespace(organization=org_a, is_superuser=True),
    )
    view._no_workspace_read_allowed = lambda req: True
    visible_ids = set(view.get_queryset().values_list("gateway_key_id", flat=True))
    assert "gw-user-forged" in visible_ids
    assert key_a1.gateway_key_id not in visible_ids


@pytest.mark.django_db
@override_settings(
    SECRET_KEY="test-secret-for-platform-key-hmac",
    INTEGRATION_ENCRYPTION_KEY="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
)
def test_platform_key_logs_persisted_with_metadata_and_zero_double_charge():
    org = Organization.objects.create(name="Org Zero Double Charge")
    plat_key = AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        gateway_key_id="gw-plat-nobill",
        key_prefix="sk-plat",
        key_hash="b" * 64,
        name="Platform Internal Gateway Key",
        is_platform_key=True,
    )
    user_key = AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        gateway_key_id="gw-user-billed",
        key_prefix="sk-user",
        key_hash="c" * 64,
        name="User BYOK Key",
        is_platform_key=False,
    )

    batch = [
        {
            "request_id": f"req-plat-{i}",
            "model": "gpt-4o-mini",
            "provider": "openai",
            "status_code": 200,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "auth_key_id": plat_key.gateway_key_id,
            "metadata": {
                "key_org_id": str(org.id),
                "fi_source": "run_prompt",
                "dataset_id": "ds-100",
                "run_id": "run-200",
                "workspace_id": "ws-300",
            },
            "request_headers": {
                "X-Agentcc-Provider-Key": ["***"],
                "X-Fi-Source": ["run_prompt"],
            },
        }
        for i in range(25)
    ]

    with (
        patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit") as mock_emit,
    ):
        saved = log_ingestion.ingest_request_logs(batch)

    assert saved == 25
    assert AgentccRequestLog.objects.filter(organization=org).count() == 25
    sample = AgentccRequestLog.objects.filter(
        organization=org, request_id="req-plat-0"
    ).first()
    assert sample is not None
    assert sample.metadata["fi_source"] == "run_prompt"
    assert sample.metadata["dataset_id"] == "ds-100"
    assert sample.metadata["run_id"] == "run-200"
    assert sample.metadata["workspace_id"] == "ws-300"
    # Zero GATEWAY_REQUEST billing events emitted for platform key rows!
    mock_emit.assert_not_called()

    # Verify a normal user key in a subsequent batch STILL emits GATEWAY_REQUEST.
    user_batch = [
        {
            "request_id": "req-user-1",
            "model": "gpt-4o-mini",
            "provider": "openai",
            "status_code": 200,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "auth_key_id": user_key.gateway_key_id,
            "metadata": {"key_org_id": str(org.id)},
        }
    ]
    with (
        patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit") as mock_emit_user,
    ):
        log_ingestion.ingest_request_logs(user_batch)
    assert mock_emit_user.called


def test_is_gateway_policy_refusal_never_maps_org_mismatch_to_guardrail():
    def _err(status_code, err_type="", err_code="", reason=None):
        exc = RuntimeError("gateway error")
        exc.status_code = status_code
        exc.body = {"error": {"type": err_type, "code": err_code}}
        if reason:
            exc.body["error"]["metadata"] = {"reason": reason, "remedy_hint": "retry"}
        return exc

    # Genuine guardrail, budget, and fail-closed policy refusals propagate.
    assert (
        is_gateway_policy_refusal(_err(403, "guardrail_error", "content_blocked"))
        is True
    )
    assert is_gateway_policy_refusal(_err(403, "", "guardrail_blocked")) is True
    assert (
        is_gateway_policy_refusal(_err(429, "rate_limit_error", "org_budget_exceeded"))
        is True
    )
    assert is_gateway_policy_refusal(_err(429, "", "budget_exceeded")) is True
    assert (
        is_gateway_policy_refusal(_err(503, "guardrail", "guardrail_unavailable"))
        is True
    )
    assert (
        is_gateway_policy_refusal(
            _err(503, "server_error", "budget_state_unavailable", "spend_not_read")
        )
        is True
    )
    # The same code from a gateway that cannot reach its Redis holds no budget.
    for reason in (None, "redis_unavailable"):
        assert (
            is_gateway_policy_refusal(
                _err(503, "server_error", "budget_state_unavailable", reason)
            )
            is False
        )
    assert (
        is_gateway_policy_refusal(
            _err(402, "invalid_request_error", "call_cap_unenforceable")
        )
        is True
    )

    # 403 org_mismatch, header/scope/auth, and generic 5xx/402 errors MUST NOT be treated as policy refusals.
    assert (
        is_gateway_policy_refusal(_err(403, "permission_error", "org_mismatch"))
        is False
    )
    assert (
        is_gateway_policy_refusal(_err(403, "permission_error", "key_scope_denied"))
        is False
    )
    assert (
        is_gateway_policy_refusal(
            _err(403, "invalid_request_error", "provider_key_header_not_allowed")
        )
        is False
    )
    assert (
        is_gateway_policy_refusal(_err(403, "permission_error", "forbidden")) is False
    )
    assert (
        is_gateway_policy_refusal(_err(502, "upstream_error", "provider_502")) is False
    )
    assert (
        is_gateway_policy_refusal(_err(503, "upstream_error", "service_unavailable"))
        is False
    )
    assert (
        is_gateway_policy_refusal(_err(402, "billing_error", "payment_required"))
        is False
    )


def _model_not_permitted(status_code=403, code="model_not_permitted", **error):
    exc = RuntimeError("gateway error")
    exc.status_code = status_code
    # As the OpenAI SDK sets it: the ``error`` object itself.
    exc.body = {"type": "permission_error", "code": code, **error}
    return exc


_ELIGIBILITY = (
    Path(__file__).resolve().parents[3] / "agentcc-gateway/internal/routing/eligibility"
)
# The gateway's reasons that are not an organization's provider lock or data
# policy. A call refused for one of these keeps its fallback.
_OTHER_REASONS = {
    "billing_mode_restricted",
    "computer_use_unavailable",
    "key_model_denied",
    "key_provider_denied",
    "managed_model_not_allowed",
    "managed_not_enabled",
    "missing_parameter",
    "model_blocked",
    "model_degraded",
    "model_deprecated",
    "model_expired",
    "no_provider_matches",
    "price_cap",
    "provider_preference_unavailable",
    "quantization",
    "server_tool_unsupported",
    "tool_history_incompatible",
}


def test_every_reason_of_the_gateway_is_an_org_rule_or_known_not_to_be():
    """Fails, and does not skip, when the gateway's source is not there."""
    reasons = {
        reason
        for source in _ELIGIBILITY.glob("*.go")
        if not source.name.endswith("_test.go")
        for reason in re.findall(
            r'^\s*(?:const\s+)?Code\w+\s*=\s*"([^"]+)"',
            source.read_text(),
            re.MULTILINE,
        )
    }
    assert reasons == _ORG_RULE_REFUSAL_REASONS | _OTHER_REASONS, (
        "Add a new reason to _ORG_RULE_REFUSAL_REASONS if it is an organization's "
        "provider lock or data policy, or else to _OTHER_REASONS."
    )


@pytest.mark.parametrize("reason", sorted(_ORG_RULE_REFUSAL_REASONS))
def test_an_org_rule_is_a_policy_refusal(reason):
    refused = _model_not_permitted(metadata={"reason": reason})
    assert is_org_rule_refusal(refused) is True
    assert is_gateway_policy_refusal(refused) is True

    refused.body = {"error": refused.body}
    assert is_org_rule_refusal(refused) is True


@pytest.mark.parametrize(
    "err",
    [
        _model_not_permitted(metadata={"reason": "key_model_denied"}),
        _model_not_permitted(metadata={"reason": "key_provider_denied"}),
        _model_not_permitted(metadata={"reason": ["org_provider_denied"]}),
        _model_not_permitted(metadata="org_provider_denied"),
        _model_not_permitted(),
        _model_not_permitted(code="provider_lock_not_allowed"),
        _model_not_permitted(code="org_mismatch"),
        _model_not_permitted(code="key_scope_denied"),
        _model_not_permitted(
            code="permission_denied", metadata={"reason": "org_provider_denied"}
        ),
        _model_not_permitted(
            status_code=502, metadata={"reason": "org_provider_denied"}
        ),
        RuntimeError("connection reset"),
    ],
)
def test_another_failure_is_not_an_org_rule(err):
    assert is_org_rule_refusal(err) is False
    assert is_gateway_policy_refusal(err) is False


def test_build_headers_and_extract_plain_key():
    headers = build_platform_gateway_headers(
        organization_id="org-1",
        source="run_prompt",
        workspace_id="ws-1",
        run_type="dataset_column",
        template_id="tpl-1",
        dataset_id="ds-1",
        run_id="run-1",
        provider_api_key="sk-plain-123",
        provider="OpenAI",
    )
    assert headers["X-Org-Id"] == "org-1"
    assert headers["X-Fi-Source"] == "run_prompt"
    assert headers["X-Fi-Workspace-Id"] == "ws-1"
    assert headers["X-Fi-Run-Type"] == "dataset_column"
    assert headers["X-Fi-Template-Id"] == "tpl-1"
    assert headers["X-Fi-Dataset-Id"] == "ds-1"
    assert headers["X-Fi-Run-Id"] == "run-1"
    assert headers[PROVIDER_KEY_HEADER] == "sk-plain-123"
    assert headers[PROVIDER_HINT_HEADER] == "openai"

    assert extract_plain_provider_key("sk-abc") == "sk-abc"
    assert extract_plain_provider_key({"api_key": "sk-dict"}) == "sk-dict"
    assert (
        extract_plain_provider_key(
            {"api_key": "sk-az", "api_base": "https://az.example"}
        )
        is None
    )
    assert extract_plain_provider_key({"aws_access_key_id": "AKIA..."}) is None

    # Reserved auth_platform_byok is stripped when caller supplies it directly.
    cleaned = platform_key_metadata(
        {PLATFORM_BYOK_RELAY: "true", "env": "prod"}, "org-1"
    )
    assert PLATFORM_BYOK_RELAY not in cleaned
    assert cleaned["env"] == "prod"


@pytest.mark.django_db
def test_get_org_gateway_client_skips_unconfigured_gateway_without_warning(
    monkeypatch,
):
    from structlog.testing import capture_logs

    from agentcc.services import gateway_client as gw_client_mod
    from agentcc.services.platform_key import (
        _gateway_v1_base_url,
        get_org_gateway_client,
    )

    for var in (
        "AGENTCC_GATEWAY_INTERNAL_URL",
        "AGENTCC_INTERNAL_URL",
        "AGENTCC_GATEWAY_URL",
        "AGENTCC_ADMIN_URL",
        "AGENTCC_ADMIN_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(gw_client_mod, "AGENTCC_ADMIN_TOKEN", "")
    monkeypatch.setenv("AGENTCC_PLATFORM_BYOK_ROUTING_ENABLED", "true")

    org = Organization.objects.create(name="Unconfigured Gateway Org")
    with (
        patch("agentcc.services.auth_bridge.provision_key") as mock_provision,
        capture_logs() as logs,
    ):
        assert _gateway_v1_base_url() == ""
        assert get_org_gateway_client(org) is None

    mock_provision.assert_not_called()
    assert not [e for e in logs if e.get("log_level") == "warning"]

    monkeypatch.setenv("AGENTCC_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8080")
    assert _gateway_v1_base_url() == "http://127.0.0.1:8080/v1"


@pytest.mark.parametrize(
    ("value", "routed"),
    [(None, False), ("", False), ("false", False), ("true", True), (" On ", True)],
)
def test_own_key_calls_get_a_gateway_client_only_with_the_switch_on(
    monkeypatch, value, routed
):
    from agentcc.services.platform_key import get_org_gateway_client

    monkeypatch.setenv("AGENTCC_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8080")
    monkeypatch.delenv("AGENTCC_PLATFORM_BYOK_ROUTING_ENABLED", raising=False)
    if value is not None:
        monkeypatch.setenv("AGENTCC_PLATFORM_BYOK_ROUTING_ENABLED", value)
    key = SimpleNamespace(gateway_key_id="gw-plat-1")
    with patch(
        "agentcc.services.platform_key.get_or_provision_org_platform_key",
        return_value=(key, "sk-agentcc-platform-unit"),
    ) as provision:
        client_pair = get_org_gateway_client("org-1")

    assert (client_pair is not None) is routed
    assert provision.called is routed


@pytest.mark.django_db
@override_settings(
    SECRET_KEY="test-secret-for-platform-key-bulk-and-notify",
    INTEGRATION_ENCRYPTION_KEY="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
)
def test_bulk_key_sync_preserves_auth_platform_byok_only_for_platform_keys():
    """Startup/periodic bulk key sync projects is_platform_key so platform keys
    keep auth_platform_byok=true while regular/forged keys never receive it."""
    from rest_framework.test import APIClient

    org = Organization.objects.create(name="Bulk Platform Sync Org")

    class FakeGatewayClient:
        def create_key(self, **kwargs):
            return {
                "id": "gw-plat-bulk-1",
                "key": "sk-agentcc-plat-bulk-raw-0123456789abcdef",
                "key_prefix": "sk-agentcc-pb",
                "models": [],
                "providers": [],
            }

        def revoke_key(self, key_id):
            return None

    with patch(
        "agentcc.services.auth_bridge.get_gateway_client",
        return_value=FakeGatewayClient(),
    ):
        platform_key, _ = get_or_provision_org_platform_key(org)

    normal_key = AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        gateway_key_id="gw-user-normal-bulk",
        key_prefix="sk-user-nb",
        key_hash="b" * 64,
        name="Normal User Key",
        is_platform_key=False,
        metadata={
            "env": "prod",
            PLATFORM_BYOK_RELAY: platform_byok_marker("gw-user-normal-bulk"),
        },
    )

    admin_token = "0123456789abcdef0123456789abcdef"
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {admin_token}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", admin_token):
        response = client.get("/agentcc/api-keys/bulk/")

    assert response.status_code == 200
    body = response.json()
    by_id = {item["id"]: item for item in body["result"]}

    plat_item = by_id[platform_key.gateway_key_id]
    assert plat_item["metadata"][PLATFORM_BYOK_RELAY] == "true"
    assert plat_item["metadata"]["org_id"] == str(org.id)
    assert plat_item["metadata"]["user_id"] == f"platform:{org.id}"

    normal_item = by_id[normal_key.gateway_key_id]
    assert PLATFORM_BYOK_RELAY not in normal_item["metadata"]
    assert normal_item["metadata"]["org_id"] == str(org.id)
    assert normal_item["metadata"]["env"] == "prod"


@pytest.mark.django_db
@override_settings(
    SECRET_KEY="test-secret-for-platform-key-update-and-notify",
    INTEGRATION_ENCRYPTION_KEY="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
)
def test_notify_and_update_key_preserve_byok_relay_only_for_platform_keys():
    """notify_gateway_key_change and update_key never strip auth_platform_byok
    from a platform key and never grant it to a non-platform key."""
    from unittest.mock import MagicMock

    from rest_framework.test import APIClient

    org = Organization.objects.create(name="Notify Update Platform Org")

    class FakeCreateClient:
        def create_key(self, **kwargs):
            return {
                "id": "gw-plat-notify-1",
                "key": "sk-agentcc-plat-notify-raw-0123456789abcdef",
                "key_prefix": "sk-agentcc-pn",
                "models": [],
                "providers": [],
            }

        def revoke_key(self, key_id):
            return None

    with patch(
        "agentcc.services.auth_bridge.get_gateway_client",
        return_value=FakeCreateClient(),
    ):
        platform_key, _ = get_or_provision_org_platform_key(org)

    normal_key = AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        gateway_key_id="gw-user-notify-forged",
        key_prefix="sk-user-nf",
        key_hash="c" * 64,
        name="Forged Notify User Key",
        is_platform_key=False,
        metadata={
            "env": "dev",
            PLATFORM_BYOK_RELAY: platform_byok_marker("gw-user-notify-forged"),
        },
    )

    mock_client = MagicMock()
    with patch(
        "agentcc.services.auth_bridge.get_gateway_client",
        return_value=mock_client,
    ):
        assert (
            auth_bridge.notify_gateway_key_change(
                key_pk=platform_key.pk,
                gateway_key_id=platform_key.gateway_key_id,
            )
            is True
        )
        plat_notify_meta = mock_client.update_key.call_args.kwargs["metadata"]
        assert plat_notify_meta[PLATFORM_BYOK_RELAY] == "true"
        assert plat_notify_meta["org_id"] == str(org.id)
        assert plat_notify_meta["user_id"] == f"platform:{org.id}"

        mock_client.update_key.reset_mock()
        assert (
            auth_bridge.notify_gateway_key_change(
                key_pk=normal_key.pk,
                gateway_key_id=normal_key.gateway_key_id,
            )
            is True
        )
        normal_notify_meta = mock_client.update_key.call_args.kwargs["metadata"]
        assert PLATFORM_BYOK_RELAY not in normal_notify_meta
        assert normal_notify_meta["org_id"] == str(org.id)

        mock_client.update_key.reset_mock()
        auth_bridge.update_key(
            platform_key,
            metadata={"env": "prod", PLATFORM_BYOK_RELAY: "tampered"},
        )
        plat_update_meta = mock_client.update_key.call_args.kwargs["metadata"]
        assert plat_update_meta[PLATFORM_BYOK_RELAY] == "true"
        assert plat_update_meta["env"] == "prod"
        assert plat_update_meta["org_id"] == str(org.id)
        assert plat_update_meta["user_id"] == f"platform:{org.id}"

        mock_client.update_key.reset_mock()
        auth_bridge.update_key(
            normal_key,
            metadata={"env": "staging", PLATFORM_BYOK_RELAY: "true"},
        )
        normal_update_meta = mock_client.update_key.call_args.kwargs["metadata"]
        assert PLATFORM_BYOK_RELAY not in normal_update_meta
        assert normal_update_meta["env"] == "staging"

    # Stored HMAC marker survives update_key so subsequent bulk sync keeps auth_platform_byok.
    platform_key.refresh_from_db()
    assert (
        platform_byok_relay(platform_key.metadata, platform_key.gateway_key_id) is True
    )
    assert platform_key.metadata["env"] == "prod"

    normal_key.refresh_from_db()
    assert PLATFORM_BYOK_RELAY not in normal_key.metadata

    admin_token = "0123456789abcdef0123456789abcdef"
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {admin_token}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", admin_token):
        bulk_resp = client.get("/agentcc/api-keys/bulk/")
    assert bulk_resp.status_code == 200
    by_id = {item["id"]: item for item in bulk_resp.json()["result"]}
    assert by_id[platform_key.gateway_key_id]["metadata"][PLATFORM_BYOK_RELAY] == "true"
    assert PLATFORM_BYOK_RELAY not in by_id[normal_key.gateway_key_id]["metadata"]
