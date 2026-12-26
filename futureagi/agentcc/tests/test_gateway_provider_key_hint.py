"""Provider key_hint and has_api_key wiring in gateway config and provider writes."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from accounts.tests.test_rbac_regressions import (
    _admin_client,
    _member_client,
    _viewer_client,
)
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.serializers.provider_credential import holds_saved_credentials
from agentcc.services.config_push import _normalize_provider_extra_config
from agentcc.services.credential_manager import mask_secret_keys
from agentcc.services.provider_key_hint import (
    KEY_HINT_FIELD,
    KEY_HINT_FIELDS,
    strip_key_hint,
    with_key_hint,
)
from tfc.logging.sentry import SENSITIVE_KEY_SUBSTRINGS

CONFIG_URL = "/agentcc/gateways/default/config/"
UPDATE_PROVIDER_URL = "/agentcc/gateways/default/update-provider/"
STORED_HINT = {"fragment": "…9876", "added_by_role": "Owner"}


@pytest.mark.unit
def test_masking_secret_names_alone_hides_the_stored_hint():
    # What a release that knows nothing of the hint does with extra_config.
    stored = with_key_hint({"weight": 2}, STORED_HINT)

    assert stored[KEY_HINT_FIELD] == STORED_HINT
    assert mask_secret_keys(stored, "__encrypted__") == {
        "weight": 2,
        KEY_HINT_FIELD: "__encrypted__",
    }


@pytest.mark.unit
def test_a_hint_under_either_name_is_stripped_unpushed_and_scrubbed():
    assert set(KEY_HINT_FIELDS) == {"_api_key_hint", "_key_hint"}
    stored = {"weight": 2, **dict.fromkeys(KEY_HINT_FIELDS, STORED_HINT)}

    assert strip_key_hint(stored) == {"weight": 2}
    with patch("agentcc.services.config_push.logger") as push_log:
        assert _normalize_provider_extra_config("openai", stored) == {"weight": 2}
    push_log.warning.assert_not_called()
    assert KEY_HINT_FIELDS <= set(SENSITIVE_KEY_SUBSTRINGS)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("extra_config", "expected"),
    [
        (with_key_hint({}, STORED_HINT), False),
        # A secret an older save left in extra_config still counts.
        (with_key_hint({"clientSecret": "synthetic-value"}, STORED_HINT), True),
    ],
)
def test_the_stored_hint_is_not_counted_as_a_saved_key(extra_config, expected):
    row = SimpleNamespace(extra_config=extra_config)
    with patch(
        "agentcc.serializers.provider_credential.saved_credentials", return_value={}
    ):
        assert holds_saved_credentials(row) is expected


def _fake_gateway_client():
    client = MagicMock()
    client.health_check.return_value = {"status": "ok"}
    client.get_config.return_value = {}
    return client


@pytest.mark.django_db
def test_update_provider_stores_carries_and_clears_key_hint(auth_client, organization):
    with (
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=_fake_gateway_client(),
        ),
        patch("agentcc.views.gateway.ensure_provider_base_url_allowed"),
    ):
        # Create a keyless-capable System One provider with a >=20-char key.
        resp = auth_client.post(
            UPDATE_PROVIDER_URL,
            {
                "name": "custom-sys1",
                "config": {
                    "api_key": "sk-proj-synthetic-example-key-9876",
                    "api_format": "systemone",
                    "base_url": "https://sys1.example.com",
                    "models": ["model-a"],
                    "create_only": True,
                },
            },
            format="json",
        )
        assert resp.status_code == 200, resp.json()

        cfg = auth_client.get(CONFIG_URL).json()["result"]["providers"]["custom-sys1"]
        assert cfg["has_api_key"] is True
        assert cfg["key_hint"]["fragment"] == "sk-proj-…9876"
        assert cfg["key_hint"]["added_by_role"] in ("Owner", "Admin")
        assert cfg["key_hint"]["added_at"] is not None

        # Unrelated update replacing extra_config preserves the stored hint and
        # ignores any client-supplied one.
        resp = auth_client.post(
            UPDATE_PROVIDER_URL,
            {
                "name": "custom-sys1",
                "config": {
                    "api_format": "systemone",
                    "base_url": "https://sys1.example.com",
                    "models": ["model-a", "model-b"],
                    KEY_HINT_FIELD: {"fragment": "spoofed-1234"},
                },
            },
            format="json",
        )
        assert resp.status_code == 200, resp.json()

        cfg = auth_client.get(CONFIG_URL).json()["result"]["providers"]["custom-sys1"]
        assert cfg["has_api_key"] is True
        assert cfg["key_hint"]["fragment"] == "sk-proj-…9876"

        # Explicit empty api_key clears the key and removes the stored hint.
        resp = auth_client.post(
            UPDATE_PROVIDER_URL,
            {
                "name": "custom-sys1",
                "config": {
                    "api_key": "",
                    "api_format": "systemone",
                    "base_url": "https://sys1.example.com",
                    "models": ["model-a", "model-b"],
                },
            },
            format="json",
        )
        assert resp.status_code == 200, resp.json()

        cred = AgentccProviderCredential.no_workspace_objects.get(
            organization=organization, provider_name="custom-sys1", deleted=False
        )
        assert KEY_HINT_FIELD not in (cred.extra_config or {})

        cfg = auth_client.get(CONFIG_URL).json()["result"]["providers"]["custom-sys1"]
        assert cfg["has_api_key"] is False
        assert "key_hint" not in cfg


@pytest.mark.django_db
def test_gateway_config_key_hint_role_gate(organization, workspace):
    admin = _admin_client(organization, workspace)
    member = _member_client(organization, workspace)
    viewer = _viewer_client(organization, workspace)

    with (
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=_fake_gateway_client(),
        ),
        patch("agentcc.views.gateway.ensure_provider_base_url_allowed"),
    ):
        resp = admin.post(
            UPDATE_PROVIDER_URL,
            {
                "name": "openai",
                "config": {
                    "api_key": "sk-proj-role-gate-example-4321",
                    "api_format": "openai",
                    "base_url": "https://api.openai.com",
                    "models": ["gpt-4o"],
                },
            },
            format="json",
        )
        assert resp.status_code == 200, resp.json()

        admin_entry = admin.get(CONFIG_URL).json()["result"]["providers"]["openai"]
        assert admin_entry["has_api_key"] is True
        assert admin_entry["key_hint"]["fragment"] == "sk-proj-…4321"
        assert admin_entry["key_hint"]["added_by_role"] == "Admin"

        member_entry = member.get(CONFIG_URL).json()["result"]["providers"]["openai"]
        assert member_entry["has_api_key"] is True
        assert "key_hint" not in member_entry

        viewer_entry = viewer.get(CONFIG_URL).json()["result"]["providers"]["openai"]
        assert viewer_entry["has_api_key"] is True
        assert "key_hint" not in viewer_entry


@pytest.mark.django_db
def test_short_api_key_stores_no_fragment(auth_client):
    with (
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=_fake_gateway_client(),
        ),
        patch("agentcc.views.gateway.ensure_provider_base_url_allowed"),
    ):
        resp = auth_client.post(
            UPDATE_PROVIDER_URL,
            {
                "name": "openai",
                "config": {
                    "api_key": "short-key-1234",
                    "api_format": "openai",
                    "base_url": "https://api.openai.com",
                    "models": ["gpt-4o"],
                },
            },
            format="json",
        )
        assert resp.status_code == 200, resp.json()

        cfg = auth_client.get(CONFIG_URL).json()["result"]["providers"]["openai"]
        assert cfg["has_api_key"] is True
        assert cfg["key_hint"]["fragment"] is None
        assert cfg["key_hint"]["added_at"] is not None
