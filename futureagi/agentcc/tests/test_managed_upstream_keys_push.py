"""Per-org managed upstream keys reach the gateway, and nothing else sees them.

The managed upstream key vault returns ``{provider_id: {api_key, key_hash,
label}}``. A push (and the bulk sync) sends those keys in
``managed_models.upstream_keys`` for an org that opts in to managed models.
A save-time validation never decrypts them, a key stored in the org config
is never sent, and an entry outside the push contract is dropped and logged
by provider id and reason only, so a key never reaches a log.
"""

import copy
import hashlib
import io
import json
import secrets
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from rest_framework import status
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from agentcc.models.managed_upstream_key import AgentccManagedUpstreamKey
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.routing_policy import AgentccRoutingPolicy
from agentcc.serializers.org_config import AgentccOrgConfigWriteSerializer
from agentcc.services import (
    config_push,
    connector_catalog,
    connector_virtual_bundles,
    managed_tool_usage,
    mcp_revisions,
)
from agentcc.services import managed_upstream_keys as keys
from agentcc.services import openrouter_provisioning as provisioning
from agentcc.services.config_push import clear_last_bulk_sync
from agentcc.services.credential_manager import decrypt_token
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.org_config_writer import write_config_version
from agentcc.tests.test_mcp_console_server_token import tool_listing
from agentcc.views.gateway import AgentccGatewayViewSet

ASSEMBLE = "agentcc.services.managed_upstream_keys.assemble_for_push"
# A random token: the admin-token check refuses a short or placeholder one.
ADMIN_TOKEN = secrets.token_hex(32)
BULK_URL = "/agentcc/org-configs/bulk/"
UPDATE_CONFIG_URL = "/agentcc/gateways/default/update-config/"
COMMAND = "agentcc_managed_upstream_keys"
Status = AgentccManagedUpstreamKey.Status
PROVISIONING_ENV = (
    provisioning.PROVISIONING_KEY_ENV,
    provisioning.LIVE_ENV,
    provisioning.MOCK_URL_ENV,
    provisioning.MOCK_KEY_ENV,
)

# Test values, not real keys.
KEY = "test-upstream-key-not-a-real-secret-0001"
NEW_KEY = "test-upstream-key-not-a-real-secret-0002"
VALID = {
    "openrouter": {
        "api_key": "valid-upstream-key-test-value",
        "key_hash": "kh_3b9e",
        "label": "acme-prod",
    },
    "groq": {"api_key": "second-valid-key-test-value", "key_hash": "kh_77a1"},
}
INVALID = {
    "empty-key": {"api_key": "", "key_hash": "kh_1", "label": "x"},
    "empty-hash": {"api_key": "leak-empty-hash-test-value", "key_hash": ""},
    "missing-hash": {"api_key": "leak-missing-hash-test-value"},
    "number-key": {"api_key": 12345678, "key_hash": "kh_2"},
    "label-number": {
        "api_key": "leak-label-number-test-value",
        "key_hash": "kh_3",
        "label": 7,
    },
    "extra-field": {
        "api_key": "leak-extra-field-test-value",
        "key_hash": "kh_4",
        "secret": "leak-extra-secret-test-value",
    },
    "camel-case": {"apiKey": "leak-camel-test-value", "keyHash": "kh_5"},
    "not-an-object": "leak-not-an-object-test-value",
    "": {"api_key": "leak-empty-provider-test-value", "key_hash": "kh_6"},
}
LEAKS = [
    "leak-empty-hash-test-value",
    "leak-missing-hash-test-value",
    "12345678",
    "leak-label-number-test-value",
    "leak-extra-field-test-value",
    "leak-extra-secret-test-value",
    "leak-camel-test-value",
    "leak-not-an-object-test-value",
    "leak-empty-provider-test-value",
]


@pytest.fixture
def managed_config(organization):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        managed_models={"enabled": True},
        routing={"strategy": "round_robin"},
        cache={"enabled": True, "default_ttl": 60},
    )


@pytest.fixture
def gateway():
    """The gateway client every push goes through, recording each push."""
    client = MagicMock()
    with patch.object(config_push, "get_gateway_client", return_value=client):
        yield client


@pytest.fixture
def no_network():
    """Any HTTP call through requests raises, so a test cannot reach a host."""
    with patch.object(
        requests.Session,
        "request",
        side_effect=requests.ConnectionError("network disabled in this test"),
    ) as request:
        yield request


@pytest.fixture
def no_provisioning_env(monkeypatch):
    for name in PROVISIONING_ENV:
        monkeypatch.delenv(name, raising=False)


def _rollout_routing(managed_models):
    return {
        "rollout": {
            "version": "candidate-1",
            "percent": 10,
            "sticky_by": "key",
            "routing": {"strategy": "round_robin"},
            "managed_models": managed_models,
        }
    }


def _pushed_payloads(gateway):
    return [call.args[1] for call in gateway.set_org_config.call_args_list]


def _logged(logs):
    return [(log["event"], log.get("provider_id"), log.get("reason")) for log in logs]


def _active_config(org):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )


def _active(org):
    return list(
        AgentccManagedUpstreamKey.objects.filter(
            organization=org, status=Status.ACTIVE
        ).values_list("provider_id", "key_hash")
    )


def _sha256(value):
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.mark.integration
class TestUpstreamKeysValidatedBeforePush:
    def test_invalid_entries_dropped_values_never_logged(
        self, organization, managed_config, caplog
    ):
        with patch(ASSEMBLE, return_value={**VALID, **INVALID}):
            with capture_logs() as logs:
                payload = config_push._build_payload(
                    str(organization.id), managed_config
                )

        assert payload["managed_models"]["upstream_keys"] == VALID
        assert payload["managed_models"]["enabled"] is True
        # The rest of the org's config still pushes.
        assert payload["routing"]["strategy"] == "round_robin"
        assert payload["cache"]["enabled"] is True
        dropped = {
            provider: reason
            for event, provider, reason in _logged(logs)
            if event == "managed_upstream_key_dropped"
        }
        assert set(dropped) == set(INVALID)
        assert all(dropped.values())
        for leak in LEAKS:
            assert leak not in repr(logs)
            assert leak not in caplog.text

    def test_bulk_sync_serves_the_valid_keys(
        self, organization, managed_config, caplog
    ):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
        clear_last_bulk_sync()
        try:
            with (
                patch(
                    ASSEMBLE,
                    return_value={**VALID, "empty-hash": INVALID["empty-hash"]},
                ),
                patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
            ):
                response = client.get(BULK_URL)
        finally:
            clear_last_bulk_sync()

        assert response.status_code == status.HTTP_200_OK, response.content
        served = response.json()["result"][str(organization.id)]
        assert served["managed_models"]["upstream_keys"] == VALID
        assert served["managed_models"]["enabled"] is True
        assert "leak-empty-hash-test-value" not in caplog.text

    def test_push_sends_the_valid_keys(self, organization, managed_config, gateway):
        with patch(
            ASSEMBLE, return_value={**VALID, "camel-case": INVALID["camel-case"]}
        ):
            assert config_push.push_org_config(str(organization.id), managed_config)

        sent = _pushed_payloads(gateway)[0]
        assert sent["managed_models"]["upstream_keys"] == VALID
        # The stored section is never changed.
        managed_config.refresh_from_db()
        assert managed_config.managed_models == {"enabled": True}

    def test_a_result_that_is_not_an_object_pushes_no_keys(
        self, organization, managed_config
    ):
        with patch(ASSEMBLE, return_value=[VALID["openrouter"]]):
            with capture_logs() as logs:
                payload = config_push._build_payload(
                    str(organization.id), managed_config
                )

        assert payload["managed_models"] == {"enabled": True}
        assert "valid-upstream-key-test-value" not in repr(logs)
        assert any(log["event"] == "managed_upstream_keys_invalid" for log in logs)

    def test_a_failing_service_is_logged_by_type_only(
        self, organization, managed_config, caplog
    ):
        error = RuntimeError("key leak-in-message-test-value rejected")
        with patch(ASSEMBLE, side_effect=error):
            with capture_logs() as logs:
                payload = config_push._build_payload(
                    str(organization.id), managed_config
                )

        assert payload["managed_models"] == {"enabled": True}
        assert payload["routing"]["strategy"] == "round_robin"
        failed = [
            log
            for log in logs
            if log["event"] == "managed_upstream_keys_assemble_failed"
        ]
        assert failed and failed[0]["error_type"] == "RuntimeError"
        assert "leak-in-message-test-value" not in repr(logs)
        assert "leak-in-message-test-value" not in caplog.text
        assert "leak-in-message-test-value" not in json.dumps(payload)

    def test_a_database_error_fails_the_build_not_the_keys(
        self, organization, managed_config, gateway
    ):
        # A keyless push would make a per-org gateway fail closed; the push
        # fails instead and the gateway keeps its last config.
        with patch(ASSEMBLE, side_effect=OperationalError("connection lost")):
            with pytest.raises(OperationalError):
                config_push._build_payload(str(organization.id), managed_config)
            assert (
                config_push.push_org_config(str(organization.id), managed_config)
                is False
            )
        gateway.set_org_config.assert_not_called()


@pytest.mark.integration
class TestManagedModelsSection:
    def test_vault_key_is_pushed_end_to_end(self, organization, managed_config):
        keys.set_key(organization, "openrouter", KEY, key_hash="kh_1", label="acme")

        with capture_logs() as logs:
            payload = config_push._build_payload(str(organization.id), managed_config)

        assert payload["managed_models"] == {
            "enabled": True,
            "upstream_keys": {
                "openrouter": {"api_key": KEY, "key_hash": "kh_1", "label": "acme"}
            },
        }
        assert KEY not in repr(logs)
        managed_config.refresh_from_db()
        assert KEY not in json.dumps(managed_config.managed_models)

    def test_save_time_validation_never_assembles_keys(
        self, organization, managed_config, gateway
    ):
        keys.set_key(organization, "openrouter", KEY, key_hash="kh_1")
        spy = MagicMock(wraps=keys.assemble_for_push)

        with patch(ASSEMBLE, spy):
            config_push.validate_org_config(managed_config)
            assert spy.call_count == 0
            assert config_push.push_org_config(str(organization.id), managed_config)
            assert spy.call_count == 1
        assert spy.call_args.args == (str(organization.id),)
        sent = _pushed_payloads(gateway)[0]
        assert sent["managed_models"]["upstream_keys"]["openrouter"]["api_key"] == KEY

    def test_org_not_opted_in_gets_no_keys(self, organization):
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            managed_models={"enabled": False, "allow_free": True},
        )
        spy = MagicMock(return_value=VALID)

        with patch(ASSEMBLE, spy):
            payload = config_push._build_payload(str(organization.id), config)

        assert payload["managed_models"] == {"enabled": False, "allow_free": True}
        spy.assert_not_called()

    # {} is the model's default: the org itself never touched managed models.
    @pytest.mark.parametrize("stored", [{"enabled": False}, {}])
    def test_rollout_candidate_opt_in_gets_keys(self, organization, stored):
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            managed_models=stored,
            routing=_rollout_routing({"enabled": True}),
        )

        with patch(ASSEMBLE, return_value=VALID):
            payload = config_push._build_payload(str(organization.id), config)

        assert payload["managed_models"] == {**stored, "upstream_keys": VALID}

    @pytest.mark.parametrize("field", ["upstream_keys", "upstreamKeys"])
    def test_a_key_stored_in_a_rollout_is_never_pushed(
        self, organization, field, caplog
    ):
        stored = {"openrouter": {"api_key": "stored-key-test-value", "key_hash": "s"}}
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            routing=_rollout_routing(
                {
                    "enabled": True,
                    field: stored,
                    "default_max_tokens_estimate": 256,
                }
            ),
        )
        before = copy.deepcopy(config.routing)

        with patch(ASSEMBLE, return_value=VALID):
            with capture_logs() as logs:
                payload = config_push._build_payload(str(organization.id), config)

        # The gateway prefers a candidate's own keys, so the overlay holds none
        # and the candidate falls back to the org's vault keys.
        assert payload["routing"]["rollout"]["managed_models"] == {
            "enabled": True,
            "default_max_tokens_estimate": config_push.MANAGED_ESTIMATE_FLOOR,
        }
        assert payload["managed_models"]["upstream_keys"] == VALID
        ignored = [
            log["fields"]
            for log in logs
            if log["event"] == "managed_upstream_keys_in_config_ignored"
        ]
        assert ignored == [[f"routing.rollout.managed_models.{field}"]]
        for text in (json.dumps(payload), repr(logs), caplog.text):
            assert "stored-key-test-value" not in text
        assert config.routing == before

    @pytest.mark.parametrize("field", ["upstream_keys", "upstreamKeys"])
    def test_saving_a_key_in_a_rollout_is_refused(self, organization, field):
        key = {"openrouter": {"api_key": "stored-key-test-value", "key_hash": "s"}}
        serializer = AgentccOrgConfigWriteSerializer(
            data={"routing": _rollout_routing({"enabled": True, field: key})},
            context={"organization": organization},
        )

        assert not serializer.is_valid()
        (error,) = serializer.errors["routing"]
        assert error.code == "secret_in_config"
        assert f"routing.rollout.managed_models.{field}" in error
        assert "stored-key-test-value" not in error
        # The same rollout without a key still saves.
        serializer = AgentccOrgConfigWriteSerializer(
            data={"routing": _rollout_routing({"enabled": True})},
            context={"organization": organization},
        )
        assert serializer.is_valid(), serializer.errors

    @pytest.mark.parametrize("field", ["upstream_keys", "upstreamKeys"])
    def test_a_key_stored_in_the_config_is_never_pushed(
        self, organization, field, caplog
    ):
        stored = {"openrouter": {"api_key": "stored-key-test-value", "key_hash": "s"}}
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            managed_models={"enabled": True, field: stored},
        )

        with patch(ASSEMBLE, return_value={}):
            with capture_logs() as logs:
                payload = config_push._build_payload(str(organization.id), config)
        assert payload["managed_models"] == {"enabled": True}

        with patch(ASSEMBLE, return_value=VALID):
            payload = config_push._build_payload(str(organization.id), config)
        assert payload["managed_models"]["upstream_keys"] == VALID
        assert "stored-key-test-value" not in json.dumps(payload)

        ignored = [
            log
            for log in logs
            if log["event"] == "managed_upstream_keys_in_config_ignored"
        ]
        assert ignored and ignored[0]["fields"] == [f"managed_models.{field}"]
        assert "stored-key-test-value" not in repr(logs)
        assert "stored-key-test-value" not in caplog.text

    def test_config_write_refuses_a_new_rollout_key_not_a_stored_one(
        self, organization, gateway
    ):
        key = {"openrouter": {"api_key": "stored-key-test-value", "key_hash": "s"}}
        with_key = _rollout_routing({"enabled": True, "upstream_keys": key})

        with pytest.raises(config_push.SecretInConfig) as refused:
            write_config_version(organization, {"routing": with_key})
        assert refused.value.paths == ("routing.rollout.managed_models.upstream_keys",)
        assert "stored-key-test-value" not in str(refused.value)

        # One stored before this check does not block saving another section.
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True, routing=with_key
        )
        config, _ = write_config_version(
            organization, {"cache": {"enabled": True, "default_ttl": 60}}
        )
        assert config.version == 2
        assert "stored-key-test-value" not in repr(_pushed_payloads(gateway))

    @pytest.mark.parametrize("field", ["upstream_keys", "upstreamKeys"])
    def test_update_config_refuses_a_new_rollout_key(
        self, auth_client, organization, managed_config, gateway, caplog, field
    ):
        key = {"openrouter": {"api_key": "stored-key-test-value", "key_hash": "s"}}

        with capture_logs() as logs:
            response = auth_client.post(
                UPDATE_CONFIG_URL,
                {"routing": _rollout_routing({"enabled": True, field: key})},
                format="json",
            )

        assert response.status_code == 400, response.content
        text = response.content.decode()
        assert f"routing.rollout.managed_models.{field}" in text
        for shown in (text, repr(logs), caplog.text):
            assert "stored-key-test-value" not in shown
        active = _active_config(organization)
        assert (active.pk, active.version) == (managed_config.pk, 1)
        assert active.routing == {"strategy": "round_robin"}
        gateway.set_org_config.assert_not_called()
        # The same rollout without a key still saves.
        response = auth_client.post(
            UPDATE_CONFIG_URL,
            {"routing": _rollout_routing({"enabled": True})},
            format="json",
        )
        assert response.status_code == 200, response.content

    def test_update_config_with_a_stored_rollout_key_saves_other_sections_only(
        self, auth_client, organization, gateway
    ):
        key = {"openrouter": {"api_key": "stored-key-test-value", "key_hash": "s"}}
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            routing=_rollout_routing({"enabled": True, "upstream_keys": key}),
        )

        response = auth_client.post(
            UPDATE_CONFIG_URL, {"cache": {"default_ttl": 60}}, format="json"
        )
        assert response.status_code == 200, response.content
        assert "stored-key-test-value" not in repr(_pushed_payloads(gateway))

        # A routing change has to take the stored key out (null deletes it).
        response = auth_client.post(
            UPDATE_CONFIG_URL, {"routing": {"strategy": "weighted"}}, format="json"
        )
        assert response.status_code == 400, response.content
        response = auth_client.post(
            UPDATE_CONFIG_URL,
            {"routing": {"rollout": {"managed_models": {"upstream_keys": None}}}},
            format="json",
        )
        assert response.status_code == 200, response.content
        assert "stored-key-test-value" not in json.dumps(
            _active_config(organization).routing
        )

    def test_an_update_that_edits_routing_in_place_is_refused_too(
        self, organization, managed_config, gateway
    ):
        def updater(config):
            config.routing.update(
                _rollout_routing({"enabled": True, "upstream_keys": VALID})
            )

        with pytest.raises(config_push.SecretInConfig):
            AgentccGatewayViewSet()._update_org_config(organization, updater)

        assert _active_config(organization).version == 1
        gateway.set_org_config.assert_not_called()

    @pytest.mark.parametrize("field", ["upstream_keys", "upstreamKeys"])
    def test_a_routing_policy_refuses_a_rollout_key(
        self, auth_client, organization, managed_config, gateway, field
    ):
        key = {"openrouter": {"api_key": "stored-key-test-value", "key_hash": "s"}}

        response = auth_client.post(
            "/agentcc/routing-policies/",
            {
                "name": "canary",
                "config": _rollout_routing({"enabled": True, field: key}),
            },
            format="json",
        )

        assert response.status_code == 400, response.content
        text = response.content.decode()
        assert f"routing.rollout.managed_models.{field}" in text
        assert "stored-key-test-value" not in text
        assert not AgentccRoutingPolicy.no_workspace_objects.filter(
            organization=organization
        ).exists()
        gateway.set_org_config.assert_not_called()

    def test_estimate_below_the_floor_is_pushed_at_the_floor(self, organization):
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            managed_models={"enabled": True, "default_max_tokens_estimate": 256},
        )

        with patch(ASSEMBLE, return_value={}):
            payload = config_push._build_payload(str(organization.id), config)

        assert (
            payload["managed_models"]["default_max_tokens_estimate"]
            == config_push.MANAGED_ESTIMATE_FLOOR
        )
        config.refresh_from_db()
        assert config.managed_models["default_max_tokens_estimate"] == 256

    def test_invalid_stored_section_is_left_out_of_a_push_but_refused_on_save(
        self, organization
    ):
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            managed_models={"enabled": True, "allow_models": "not-a-list"},
            routing={"strategy": "round_robin"},
        )

        with patch(ASSEMBLE, return_value=VALID) as assemble:
            with capture_logs() as logs:
                payload = config_push._build_payload(str(organization.id), config)
        assert "managed_models" not in payload
        assert payload["routing"]["strategy"] == "round_robin"
        assemble.assert_not_called()
        dropped = [
            log for log in logs if log["event"] == "managed_models_section_dropped"
        ]
        assert dropped and dropped[0]["fields"] == ["allow_models"]
        assert "not-a-list" not in repr(logs)

        with pytest.raises(config_push.OrgConfigRejected, match="allow_models"):
            config_push.validate_org_config(config)

    @pytest.mark.parametrize("stored", [None, {}])
    def test_no_section_is_sent_when_none_is_stored(self, organization, stored):
        config = AgentccOrgConfig(organization=organization, managed_models=stored)

        with patch(ASSEMBLE, return_value=VALID) as assemble:
            payload = config_push._build_payload(str(organization.id), config)

        assert "managed_models" not in payload
        assemble.assert_not_called()


def _save_settings(org, user, client):
    response = client.post(
        UPDATE_CONFIG_URL, {"cache": {"default_ttl": 120}}, format="json"
    )
    assert response.status_code == 200, response.content


def _sync_routing_policies(org, user, client):
    response = client.post("/agentcc/routing-policies/sync/", {}, format="json")
    assert response.status_code == 200, response.content


def _connect_server(org, user, client):
    with patch(
        "agentcc.services.gateway_admin.mcp_probe.probe",
        return_value=tool_listing("search"),
    ):
        connector_catalog.add_connector(
            org,
            "linear",
            provider_id="api-key",
            mode=None,
            url_variables={},
            actor=user,
            credential="synthetic-connector-value-0001",
        )


def _remove_server(org, user, client):
    connector_catalog.remove_connector(org, "github", actor=user)


def _save_bundle(org, user, client):
    connector_virtual_bundles.save_virtual_bundle(
        org, slug="ops-bundle", connectors=["github"], actor=user
    )


def _edit_mcp(org, user, client):
    def updater(config):
        config.mcp = {**config.mcp, "pinning": {"mode": "quarantine"}}

    mcp_revisions.write_config_version_with(
        org, updater, description="Pin tools", user=user
    )


KEPT_SECTIONS = {
    "managed_models": {"enabled": True, "deny_models": ["example-model"]},
    "tools": {"policy": {"zdr_required": True}},
    "identity": {"require_human_sponsor": True},
}


@pytest.mark.integration
class TestUnrelatedSavesKeepTheOptIn:
    @pytest.mark.parametrize(
        "save",
        [
            _save_settings,
            _sync_routing_policies,
            _connect_server,
            _remove_server,
            _save_bundle,
            _edit_mcp,
        ],
    )
    def test_the_new_version_and_its_push_keep_the_opt_in_and_keys(
        self, save, organization, user, auth_client, gateway
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": {
                    "github": {
                        "url": "https://api.github.com/mcp",
                        "catalog_ref": "github/remote@1.0.0",
                    }
                },
            },
            **copy.deepcopy(KEPT_SECTIONS),
        )
        keys.set_key(organization, "openrouter", KEY, key_hash="kh_1")
        gateway.reset_mock()

        save(organization, user, auth_client)

        active = _active_config(organization)
        assert active.version == 2
        assert {name: getattr(active, name) for name in KEPT_SECTIONS} == KEPT_SECTIONS
        sent = _pushed_payloads(gateway)[-1]["managed_models"]
        assert sent["enabled"] is True
        assert sent["deny_models"] == ["example-model"]
        assert sent["upstream_keys"]["openrouter"]["api_key"] == KEY

    def test_the_managed_tools_switch_keeps_the_sections(
        self, organization, user, workspace
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            **copy.deepcopy(KEPT_SECTIONS),
        )

        managed_tool_usage.apply_settings_change(
            organization, workspace, {"enabled": True}, user
        )

        active = _active_config(organization)
        assert active.version == 2
        assert active.managed_models == KEPT_SECTIONS["managed_models"]
        assert active.identity == KEPT_SECTIONS["identity"]
        assert active.tools == {**KEPT_SECTIONS["tools"], "managed": {"enabled": True}}


def _call(*args):
    out, err = io.StringIO(), io.StringIO()
    call_command(COMMAND, *args, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


@pytest.mark.integration
@pytest.mark.usefixtures("no_provisioning_env")
# Transactional, so each write's push runs when it commits, as in production,
# and the command reports it.
@pytest.mark.django_db(transaction=True)
class TestCommand:
    def test_command_never_prints_key(
        self, organization, managed_config, gateway, no_network, tmp_path
    ):
        key_file, new_key_file = tmp_path / "key", tmp_path / "new-key"
        key_file.write_text(KEY + "\n")
        new_key_file.write_text(NEW_KEY)
        org_id = str(organization.id)
        outputs = []

        with capture_logs() as logs:
            outputs.append(
                _call(
                    org_id,
                    "--set",
                    "--provider",
                    "openrouter",
                    "--key-file",
                    str(key_file),
                    "--label",
                    "acme",
                    "--limit-usd",
                    "25",
                )
            )
            outputs.append(_call(org_id, "--show"))
            outputs.append(_call(org_id, "--rotate", "--key-file", str(new_key_file)))
            outputs.append(_call(org_id, "--revoke"))
            outputs.append(_call(org_id, "--show"))

        text = "\n".join(out + err for out, err in outputs)
        for value in (KEY, NEW_KEY):
            assert value not in text
            assert value not in repr(logs)
        # --show prints the provider, key hash, label, status and limit.
        show = outputs[1][0]
        row = AgentccManagedUpstreamKey.objects.get(
            organization=organization, key_hash=_sha256(KEY)
        )
        assert decrypt_token(row.encrypted_key) == KEY
        assert (
            f"openrouter key_hash={row.key_hash} label=acme status=active limit_usd=25.00"
            in show
        )
        final = outputs[4][0]
        assert "status=revoked" in final and "status=disabled" in final
        # The set pushed the key; the rotate pushed the new one; the revoke's
        # push dropped it.
        pushed = _pushed_payloads(gateway)
        assert pushed[0]["managed_models"]["upstream_keys"]["openrouter"] == {
            "api_key": KEY,
            "key_hash": _sha256(KEY),
            "label": "acme",
        }
        assert (
            pushed[1]["managed_models"]["upstream_keys"]["openrouter"]["api_key"]
            == NEW_KEY
        )
        assert "upstream_keys" not in pushed[-1]["managed_models"]
        assert "gateway: config pushed" in outputs[0][0]
        # The upstream disables were dry runs: printed, never sent.
        assert (
            f"Would send: PATCH {provisioning.LIVE_BASE_URL}/keys/{_sha256(KEY)}"
            in outputs[2][0]
        )
        no_network.assert_not_called()

    def test_provision_without_live_switches_is_a_dry_run(
        self, organization, managed_config, gateway, no_network
    ):
        out, _ = _call(str(organization.id), "--provision", "--limit-usd", "10")

        assert "Dry run, nothing sent" in out
        assert f"Would send: POST {provisioning.LIVE_BASE_URL}/keys" in out
        assert _active(organization) == []
        gateway.set_org_config.assert_not_called()
        no_network.assert_not_called()

    @pytest.mark.parametrize(
        "limit", ["abc", "-1", "1.001", "NaN", "Infinity", "1e30", "10000000000"]
    )
    def test_an_unusable_limit_is_refused_before_anything_runs(
        self, organization, managed_config, gateway, no_network, limit
    ):
        with pytest.raises(CommandError, match="must be a USD amount"):
            _call(str(organization.id), "--provision", f"--limit-usd={limit}")

        assert _active(organization) == []
        gateway.set_org_config.assert_not_called()
        no_network.assert_not_called()

    def test_command_reports_a_failed_push(
        self, organization, managed_config, gateway, tmp_path
    ):
        gateway.set_org_config.side_effect = GatewayClientError(
            "Gateway returned 503", status_code=503
        )
        key_file = tmp_path / "key"
        key_file.write_text(KEY)

        out, _ = _call(str(organization.id), "--set", "--key-file", str(key_file))

        assert "gateway: push failed" in out
        assert _active(organization) == [("openrouter", _sha256(KEY))]

    def test_set_refuses_second_key_and_unreadable_file(
        self, organization, managed_config, gateway, tmp_path
    ):
        key_file = tmp_path / "key"
        key_file.write_text(KEY)
        org_id = str(organization.id)
        _call(org_id, "--set", "--key-file", str(key_file), "--key-hash", "kh_1")

        with pytest.raises(CommandError, match="already has an active openrouter"):
            _call(org_id, "--set", "--key-file", str(key_file), "--key-hash", "kh_2")
        two_keys = tmp_path / "two"
        two_keys.write_text(f"{KEY}\n{NEW_KEY}")
        with pytest.raises(CommandError) as refused:
            _call(org_id, "--rotate", "--key-file", str(two_keys))
        assert KEY not in str(refused.value)
        with pytest.raises(CommandError, match="Cannot read --key-file"):
            _call(org_id, "--rotate", "--key-file", str(tmp_path / "missing"))
        with pytest.raises(CommandError, match="No organization"):
            _call("not-a-uuid", "--show")
        assert _active(organization) == [("openrouter", "kh_1")]
