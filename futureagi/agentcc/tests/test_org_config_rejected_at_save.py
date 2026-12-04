"""A config version the gateway contract rejects must not become active."""

import json
import uuid
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.renderers import JSONRenderer

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import (
    GATEWAY_SYNC_WARNING,
    ORG_PAYLOAD_MAX_BYTES,
    OrgConfigRejected,
    push_org_config,
    rendered_org_payload,
    validate_org_config,
)

# A key the dashboard used to write. The per-org gateway contract has no such field.
REJECTED_ROUTING = {"default_strategy": "round-robin"}

# Text the contract reads as a float that is not finite, in sections outside
# the provider settings.
NOT_FINITE_SECTIONS = [
    ("routing", {"adaptive": {"smoothing_factor": "NaN"}}),
    ("routing", {"adaptive": {"smoothing_factor": "1e999"}}),
    ("routing", {"mirror": {"rules": [{"sample_rate": "NaN"}]}}),
    ("budgets", {"org_limit": "inf"}),
]

# A model_map that renders larger than the 1 MiB one org may use.
BIG_MAP = {f"m{i:06d}": "p" * 100 for i in range(12000)}

# About 0.6 MB as UTF-8 and 1.2 MB as rendered: the renderer writes each
# U+2028 as the six-byte escape.
LINE_SEPARATOR_MAP = {f"m{i:04d}": " " * 100 for i in range(2000)}


@pytest.fixture
def gateway_id():
    return "default"


def _make_config(organization, version=1, is_active=True, **fields):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=version, is_active=is_active, **fields
    )


def _versions(organization):
    return list(
        AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
        .order_by("version")
        .values_list("version", "is_active")
    )


class TestValidateOrgConfig:
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_names_every_rejected_field(self, _providers, _policies):
        config = AgentccOrgConfig(
            organization_id=uuid.uuid4(),
            routing=REJECTED_ROUTING,
            mcp={"guardrails": {"custom_patterns": []}},
        )

        with pytest.raises(OrgConfigRejected) as rejected:
            validate_org_config(config)

        assert "routing.default_strategy" in str(rejected.value)
        assert "mcp.guardrails.custom_patterns" in str(rejected.value)

    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_accepts_a_config_the_contract_accepts(self, _providers, _policies):
        config = AgentccOrgConfig(
            organization_id=uuid.uuid4(), routing={"strategy": "round_robin"}
        )

        validate_org_config(config)

    @pytest.mark.parametrize(("section", "fields"), NOT_FINITE_SECTIONS)
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_refuses_a_number_that_is_not_finite(
        self, _providers, _policies, section, fields
    ):
        # The contract reads the text as a float, and JSON cannot hold it:
        # the push and the bulk sync would both fail, and the gateway would
        # keep the org's previous config. No key policy is needed for this.
        config = AgentccOrgConfig(organization_id=uuid.uuid4(), **{section: fields})

        with pytest.raises(OrgConfigRejected) as rejected:
            validate_org_config(config)

        message = str(rejected.value)
        assert section in message
        assert "not finite" in message
        assert "1e999" not in message
        assert rejected.value.__cause__ is None

    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_refuses_a_config_over_the_per_org_size_limit(self, _providers, _policies):
        config = AgentccOrgConfig(organization_id=uuid.uuid4(), model_map=BIG_MAP)

        with pytest.raises(OrgConfigRejected) as rejected:
            validate_org_config(config)

        assert "1 MiB" in str(rejected.value)
        assert "m000001" not in str(rejected.value)

    def test_a_payload_is_measured_as_the_bytes_the_renderer_writes(self):
        # JSONRenderer escapes U+2028 and U+2029, six bytes each where UTF-8
        # takes three, so the size counted must be that of its output.
        body = {"model_map": {"m ": "a b c"}, "weight": 1.5}

        assert rendered_org_payload(body, max_bytes=None) == JSONRenderer().render(body)

    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_refuses_a_config_whose_rendered_size_is_over_the_limit(
        self, _providers, _policies
    ):
        # Under 1 MiB as UTF-8, over it once each U+2028 is escaped.
        utf8 = json.dumps(LINE_SEPARATOR_MAP, ensure_ascii=False).encode()
        assert len(utf8) < ORG_PAYLOAD_MAX_BYTES
        config = AgentccOrgConfig(
            organization_id=uuid.uuid4(), model_map=LINE_SEPARATOR_MAP
        )

        with pytest.raises(OrgConfigRejected) as rejected:
            validate_org_config(config)

        assert "1 MiB" in str(rejected.value)


class TestAPushThatCannotBeSent:
    """A stored version saved before these checks is logged, not sent."""

    @pytest.mark.parametrize(
        ("fields", "reason"),
        [
            ({"routing": {"adaptive": {"smoothing_factor": "NaN"}}}, "non_finite"),
            ({"routing": REJECTED_ROUTING}, "contract_error"),
        ],
    )
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_is_logged_as_unbuilt_by_org_and_reason_only(
        self, _providers, _policies, fields, reason
    ):
        org_id = str(uuid.uuid4())
        config = AgentccOrgConfig(organization_id=org_id, version=3, **fields)

        with (
            patch("agentcc.services.config_push.get_gateway_client") as client,
            patch("agentcc.services.config_push.logger") as push_logger,
        ):
            synced = push_org_config(org_id, config)

        assert synced is False
        client.return_value.set_org_config.assert_not_called()
        events = [
            call.kwargs
            for call in push_logger.warning.call_args_list
            if call.args == ("org_config_unbuilt",)
        ]
        assert events == [{"org_id": org_id, "reason": reason}]
        logged = str(push_logger.mock_calls)
        assert "NaN" not in logged
        assert "round-robin" not in logged


@pytest.mark.integration
@pytest.mark.api
class TestRejectedConfigDoesNotBecomeActive:
    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_config_keeps_the_active_version(
        self, mock_push, auth_client, gateway_id, organization
    ):
        _make_config(organization, routing={"strategy": "round_robin"})

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-config/",
            {"routing": REJECTED_ROUTING},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "routing.default_strategy" in json.dumps(response.json())
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    )
    def test_create_keeps_the_active_version(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization)

        response = auth_client.post(
            "/agentcc/org-configs/", {"routing": REJECTED_ROUTING}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "routing.default_strategy" in json.dumps(response.json())
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    )
    def test_activate_refuses_an_older_rejected_version(
        self, mock_push, auth_client, organization
    ):
        stale = _make_config(
            organization, version=1, is_active=False, routing=REJECTED_ROUTING
        )
        _make_config(organization, version=2, is_active=True)

        response = auth_client.post(f"/agentcc/org-configs/{stale.id}/activate/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "routing.default_strategy" in json.dumps(response.json())
        assert _versions(organization) == [(1, False), (2, True)]
        mock_push.assert_not_called()

    @pytest.mark.parametrize(("section", "fields"), NOT_FINITE_SECTIONS)
    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    )
    def test_create_refuses_a_number_that_is_not_finite(
        self, mock_push, auth_client, organization, section, fields
    ):
        _make_config(organization)

        response = auth_client.post(
            "/agentcc/org-configs/", {section: fields}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not finite" in json.dumps(response.json())
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @pytest.mark.parametrize(("section", "fields"), NOT_FINITE_SECTIONS)
    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_config_refuses_a_number_that_is_not_finite(
        self, mock_push, auth_client, gateway_id, organization, section, fields
    ):
        _make_config(organization, routing={"strategy": "round_robin"})

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-config/",
            {section: fields},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not finite" in json.dumps(response.json())
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_a_stored_number_that_is_not_finite_blocks_later_updates(
        self, mock_push, auth_client, gateway_id, organization
    ):
        # A version saved before this check holds "NaN". update-config copies
        # routing forward, so a save that leaves routing alone is refused
        # with the section named, rather than carrying it into a new version
        # the gateway cannot load.
        _make_config(organization, routing={"adaptive": {"smoothing_factor": "NaN"}})

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-config/",
            {"model_map": {"model-a": "custom"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "routing" in response.json()["message"]
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    )
    def test_activate_refuses_an_older_version_that_is_not_finite(
        self, mock_push, auth_client, organization
    ):
        stale = _make_config(
            organization, version=1, is_active=False, budgets={"org_limit": "inf"}
        )
        _make_config(organization, version=2, is_active=True)

        response = auth_client.post(f"/agentcc/org-configs/{stale.id}/activate/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "budgets" in json.dumps(response.json())
        assert _versions(organization) == [(1, False), (2, True)]
        mock_push.assert_not_called()

    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    )
    def test_create_refuses_a_config_over_the_size_limit(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization)

        response = auth_client.post(
            "/agentcc/org-configs/", {"model_map": BIG_MAP}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "1 MiB" in response.json()["message"]
        assert "m000001" not in response.content.decode()
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=False,
    )
    def test_a_failed_push_does_not_promise_a_restart(
        self, mock_push, auth_client, organization
    ):
        # Running gateways keep the previous config until a sync succeeds; a
        # restart is not what applies the change.
        _make_config(organization)

        response = auth_client.post(
            "/agentcc/org-configs/", {"routing": {"strategy": "fastest"}}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["gateway_synced"] is False
        assert result["gateway_warning"] == GATEWAY_SYNC_WARNING
        assert "restart" not in result["gateway_warning"]

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_routing_policy_sync_keeps_the_active_version(
        self, mock_push, auth_client, organization
    ):
        # The sync writes routing as {"policies": ...}, which the contract has
        # no field for, so it must not replace the active version.
        _make_config(organization, routing={"strategy": "round_robin"})

        response = auth_client.post(
            "/agentcc/routing-policies/",
            {"name": "fastest", "config": {"strategy": "fastest"}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is False
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()
