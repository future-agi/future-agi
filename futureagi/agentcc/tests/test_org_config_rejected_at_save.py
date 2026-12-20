"""A config version the gateway contract rejects must not become active."""

import json
import uuid
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.renderers import JSONRenderer

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.routing_policy import AgentccRoutingPolicy
from agentcc.services import routing_policy_merge
from agentcc.services.config_push import (
    GATEWAY_SYNC_WARNING,
    ORG_PAYLOAD_MAX_BYTES,
    ROUTING_POLICY_NO_CONFIG_WARNING,
    OrgConfigRejected,
    _build_payload,
    clear_last_bulk_sync,
    push_org_config,
    remember_last_bulk_sync,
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

# Routing as the Fallbacks page saves it, straight into the org config.
UI_SAVED_ROUTING = {
    "fallback_enabled": True,
    "fallback_on_status_codes": [429, 503],
    "model_fallbacks": {"gpt-4o": ["gpt-4o-mini"]},
    "failover": {"enabled": True, "max_attempts": 3},
    "retry": {"enabled": True, "max_retries": 2},
}

# Policy configs the contract takes but the gateway cannot decode, with the
# field path a refusal names.
UNREADABLE_POLICIES = [
    ({"adaptive": {"smoothing_factor": "NaN"}}, "adaptive"),
    ({"adaptive": {"smoothing_factor": "1e999"}}, "adaptive"),
    ({"failover": {"max_attempts": 2**63}}, "failover.max_attempts"),
]

CLIENT = "agentcc.services.config_push.get_gateway_client"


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


def _active_routing(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    ).routing


def _make_policy(organization, name, config, is_active=True, version=1):
    return AgentccRoutingPolicy.no_workspace_objects.create(
        organization=organization,
        name=name,
        version=version,
        config=config,
        is_active=is_active,
    )


def _pushed_routing(mock_push):
    """The routing the gateway receives for the config passed to the last push."""
    org_id, config = mock_push.call_args.args
    with patch("agentcc.services.config_push._assemble_providers", return_value={}):
        return _build_payload(org_id, config)["routing"]


def _sent_routing(client):
    """The routing in each payload the patched gateway client was sent."""
    return [
        call.args[1]["routing"]
        for call in client.return_value.set_org_config.call_args_list
    ]


def _policy_rows(organization):
    return list(
        AgentccRoutingPolicy.no_workspace_objects.filter(organization=organization)
        .order_by("name", "version")
        .values_list("name", "version", "is_active")
    )


class TestValidateOrgConfig:
    @pytest.mark.usefixtures("empty_metadata_properties")
    @patch("agentcc.services.config_push._load_routing_policies", return_value=[])
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_names_every_rejected_field(self, _providers, _policies, _routing):
        config = AgentccOrgConfig(
            organization_id=uuid.uuid4(),
            routing=REJECTED_ROUTING,
            mcp={"guardrails": {"custom_patterns": []}},
        )

        with pytest.raises(OrgConfigRejected) as rejected:
            validate_org_config(config)

        assert "routing.default_strategy" in str(rejected.value)
        assert "mcp.guardrails.custom_patterns" in str(rejected.value)

    @pytest.mark.usefixtures("empty_metadata_properties")
    @patch("agentcc.services.config_push._load_routing_policies", return_value=[])
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_accepts_a_config_the_contract_accepts(
        self, _providers, _policies, _routing
    ):
        config = AgentccOrgConfig(
            organization_id=uuid.uuid4(), routing={"strategy": "round_robin"}
        )

        validate_org_config(config)

    @pytest.mark.parametrize(("section", "fields"), NOT_FINITE_SECTIONS)
    @pytest.mark.usefixtures("empty_metadata_properties")
    @patch("agentcc.services.config_push._load_routing_policies", return_value=[])
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_refuses_a_number_that_is_not_finite(
        self, _providers, _policies, _routing, section, fields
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

    @pytest.mark.usefixtures("empty_metadata_properties")
    @patch("agentcc.services.config_push._load_routing_policies", return_value=[])
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_refuses_a_config_over_the_per_org_size_limit(
        self, _providers, _policies, _routing
    ):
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

    @pytest.mark.usefixtures("empty_metadata_properties")
    @patch("agentcc.services.config_push._load_routing_policies", return_value=[])
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_refuses_a_config_whose_rendered_size_is_over_the_limit(
        self, _providers, _policies, _routing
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
    @pytest.mark.usefixtures("empty_metadata_properties")
    @patch("agentcc.services.config_push._load_routing_policies", return_value=[])
    @patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_is_logged_as_unbuilt_by_org_and_reason_only(
        self, _providers, _policies, _routing, fields, reason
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
    def test_routing_policy_overlays_the_saved_routing_in_the_push(
        self, mock_push, auth_client, organization
    ):
        # The sync used to write routing as {"policies": ...}, which the
        # contract has no field for. The saved routing is now kept as is and
        # the policy's own fields are laid over it in what is pushed.
        _make_config(
            organization, routing={"strategy": "round_robin", "default_model": "o3"}
        )

        response = auth_client.post(
            "/agentcc/routing-policies/",
            {"name": "fastest", "config": {"strategy": "fastest"}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is True
        assert _versions(organization) == [(1, False), (2, True)]
        assert _active_routing(organization) == {
            "strategy": "round_robin",
            "default_model": "o3",
        }
        assert _pushed_routing(mock_push) == {
            "strategy": "fastest",
            "default_model": "o3",
        }
        mock_push.assert_called_once()

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_routing_policy_the_contract_lacks_is_refused_at_save(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization, routing={"strategy": "round_robin"})
        previous = _make_policy(organization, "smart", {"strategy": "fastest"})

        response = auth_client.post(
            "/agentcc/routing-policies/",
            {
                "name": "smart",
                "config": {
                    "rules": [
                        {
                            "when": {"provider": "openai"},
                            "route_to": {"provider": "openai", "model": "gpt-4o"},
                        }
                    ]
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "rules: Extra inputs are not permitted" in json.dumps(response.json())
        # Refused before the previous version is deactivated or a new one written.
        previous.refresh_from_db()
        assert previous.is_active is True
        assert previous.config == {"strategy": "fastest"}
        assert list(
            AgentccRoutingPolicy.no_workspace_objects.filter(
                organization=organization
            ).values_list("version", "is_active")
        ) == [(1, True)]
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_sync_names_an_active_policy_the_contract_lacks(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization, routing={"strategy": "round_robin"})
        # A row saved before configs were checked at save time.
        _make_policy(
            organization, "legacy", {"default_strategy": "round-robin"}, version=3
        )

        response = auth_client.post("/agentcc/routing-policies/sync/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = json.dumps(response.json())
        assert "'legacy' v3" in body
        assert "default_strategy: Extra inputs are not permitted" in body
        assert "gateway restart" not in body
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_sync_names_a_saved_routing_the_contract_lacks(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization, routing=REJECTED_ROUTING)

        response = auth_client.post("/agentcc/routing-policies/sync/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = json.dumps(response.json())
        assert "routing.default_strategy" in body
        assert "gateway restart" not in body
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @patch("agentcc.services.config_push.push_org_config", return_value=False)
    def test_sync_keeps_the_shared_warning_when_the_gateway_is_unreachable(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization, routing={"strategy": "round_robin"})
        _make_policy(organization, "fastest", {"strategy": "fastest"})

        response = auth_client.post("/agentcc/routing-policies/sync/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["gateway_synced"] is False
        assert result["gateway_warning"] == GATEWAY_SYNC_WARNING
        mock_push.assert_called_once()

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_sync_with_no_org_config_says_so(
        self, mock_push, auth_client, organization
    ):
        _make_policy(organization, "fastest", {"strategy": "fastest"})

        response = auth_client.post("/agentcc/routing-policies/sync/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["gateway_synced"] is False
        assert result["gateway_warning"] == ROUTING_POLICY_NO_CONFIG_WARNING
        mock_push.assert_not_called()

    def test_a_save_beside_an_active_policy_the_contract_lacks_skips_it(
        self, auth_client, organization
    ):
        # Not an explicit sync: the stored policy the contract refuses is
        # left out, and the push carries the new one.
        _make_config(organization, routing={"strategy": "round_robin"})
        _make_policy(
            organization, "legacy", {"default_strategy": "round-robin"}, version=3
        )

        remember_last_bulk_sync([organization.id])
        try:
            with patch(CLIENT) as client:
                response = auth_client.post(
                    "/agentcc/routing-policies/",
                    {"name": "fastest", "config": {"strategy": "fastest"}},
                    format="json",
                )
        finally:
            clear_last_bulk_sync()

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is True
        assert _versions(organization) == [(1, False), (2, True)]
        assert _sent_routing(client) == [{"strategy": "fastest"}]

    @pytest.mark.parametrize(("config", "path"), UNREADABLE_POLICIES)
    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_a_policy_the_gateway_cannot_read_is_refused_at_save(
        self, mock_push, auth_client, organization, config, path
    ):
        _make_config(organization, routing={"strategy": "round_robin"})

        response = auth_client.post(
            "/agentcc/routing-policies/",
            {"name": "odd", "config": config},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert path in json.dumps(response.json())
        assert _policy_rows(organization) == []
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    def test_a_stored_policy_the_gateway_cannot_read_is_skipped_by_a_save(
        self, auth_client, gateway_id, organization
    ):
        # Saved before such values were refused. A Fallbacks save still
        # becomes active and is pushed, without the policy.
        _make_config(organization, routing={"strategy": "round_robin"})
        odd = _make_policy(
            organization, "odd", {"adaptive": {"smoothing_factor": "NaN"}}
        )

        remember_last_bulk_sync([organization.id])
        try:
            with (
                patch(CLIENT) as client,
                patch.object(routing_policy_merge, "logger") as merge_logger,
            ):
                response = auth_client.post(
                    f"/agentcc/gateways/{gateway_id}/update-config/",
                    {"routing": {"fallback_enabled": True}},
                    format="json",
                )
        finally:
            clear_last_bulk_sync()

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is True
        assert _versions(organization) == [(1, False), (2, True)]
        assert _sent_routing(client) == [
            {"strategy": "round_robin", "fallback_enabled": True}
        ]
        merge_logger.warning.assert_any_call(
            "routing_policy_skipped",
            policy_id=str(odd.id),
            policy_version=1,
            error_locations=["adaptive"],
        )
        assert "odd" not in str(merge_logger.mock_calls)

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_sync_names_an_active_policy_the_gateway_cannot_read(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization, routing={"strategy": "round_robin"})
        _make_policy(
            organization, "odd", {"adaptive": {"smoothing_factor": "NaN"}}, version=3
        )

        response = auth_client.post("/agentcc/routing-policies/sync/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = json.dumps(response.json())
        assert "'odd' v3" in body
        assert "adaptive" in body
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @pytest.mark.parametrize(
        "config",
        [
            {"adaptive": {"smoothing_factor": "NaN"}},
            {"default_strategy": "round-robin"},
        ],
    )
    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_activate_refuses_a_version_the_gateway_cannot_apply(
        self, mock_push, auth_client, organization, config
    ):
        _make_config(organization, routing={"strategy": "round_robin"})
        _make_policy(organization, "smart", {"strategy": "fastest"})
        stale = _make_policy(organization, "smart", config, is_active=False, version=2)

        response = auth_client.post(f"/agentcc/routing-policies/{stale.id}/activate/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = json.dumps(response.json())
        assert "'smart' v2" in body
        assert next(iter(config)) in body
        assert _policy_rows(organization) == [("smart", 1, True), ("smart", 2, False)]
        assert _versions(organization) == [(1, True)]
        mock_push.assert_not_called()

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_an_empty_failover_block_keeps_the_saved_failover_group(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization, routing=UI_SAVED_ROUTING)
        _make_policy(
            organization,
            "a",
            {"failover": {}, "retry": {}, "fallback_on_status_codes": []},
        )

        response = auth_client.post("/agentcc/routing-policies/sync/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is True
        assert _pushed_routing(mock_push) == UI_SAVED_ROUTING

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_several_active_policies_resolve_by_name_precedence(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization, routing={"strategy": "round_robin"})
        # Inserted in reverse name order, so row order cannot decide the result.
        _make_policy(
            organization,
            "b-cheap",
            {
                "strategy": "cost_optimized",
                "fallback_enabled": True,
                "default_model": "gpt-4o-mini",
                "model_fallbacks": {
                    "gpt-4o": ["gemini-2.0-flash"],
                    "o3": ["o4-mini"],
                },
                "retry": {"enabled": True, "initial_delay": "1s"},
            },
        )
        _make_policy(
            organization,
            "a-fast",
            {
                "strategy": "fastest",
                "fallbackEnabled": False,
                "model_fallbacks": {"gpt-4o": ["gpt-4o-mini"]},
                "retry": {"enabled": True, "max_retries": 2},
            },
        )

        response = auth_client.post("/agentcc/routing-policies/sync/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is True
        assert _versions(organization) == [(1, False), (2, True)]
        assert _active_routing(organization) == {"strategy": "round_robin"}
        # a-fast sets fallback_enabled and retry, so it supplies the whole
        # failover group; b-cheap's retry block is not blended in.
        assert _pushed_routing(mock_push) == {
            "strategy": "fastest",
            "fallback_enabled": False,
            "default_model": "gpt-4o-mini",
            "model_fallbacks": {"gpt-4o": ["gpt-4o-mini"], "o3": ["o4-mini"]},
            "retry": {"enabled": True, "max_retries": 2},
        }
        mock_push.assert_called_once()

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_no_active_policy_pushes_the_ui_saved_routing_unchanged(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization, routing=UI_SAVED_ROUTING)
        _make_policy(organization, "fastest", {"strategy": "fastest"}, is_active=False)

        response = auth_client.post("/agentcc/routing-policies/sync/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is True
        assert _active_routing(organization) == UI_SAVED_ROUTING
        assert _pushed_routing(mock_push) == UI_SAVED_ROUTING
        mock_push.assert_called_once()

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_top_ranked_policy_supplies_the_whole_failover_group(
        self, mock_push, auth_client, organization
    ):
        _make_config(organization, routing=UI_SAVED_ROUTING)
        _make_policy(organization, "b", {"fallback_enabled": True})
        _make_policy(organization, "a", {"failover": {"enabled": False}})

        response = auth_client.post("/agentcc/routing-policies/sync/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is True
        # Failover stays off: neither b's flag nor the saved group is mixed in.
        assert _pushed_routing(mock_push) == {
            "failover": {"enabled": False},
            "model_fallbacks": {"gpt-4o": ["gpt-4o-mini"]},
        }
        assert _active_routing(organization) == UI_SAVED_ROUTING

    def test_deleting_the_last_active_policy_restores_the_ui_saved_routing(
        self, auth_client, organization
    ):
        _make_config(organization, routing=UI_SAVED_ROUTING)
        remember_last_bulk_sync([organization.id])
        try:
            with patch(CLIENT) as client:
                created = auth_client.post(
                    "/agentcc/routing-policies/",
                    {"name": "no-failover", "config": {"failover": {"enabled": False}}},
                    format="json",
                )
                assert created.status_code == status.HTTP_200_OK, created.json()
                assert created.json()["result"]["gateway_synced"] is True

                response = auth_client.delete(
                    f"/agentcc/routing-policies/{created.json()['result']['id']}/"
                )
        finally:
            clear_last_bulk_sync()

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is True
        assert _active_routing(organization) == UI_SAVED_ROUTING
        # What each push sent, as built when it ran.
        first, second = _sent_routing(client)
        assert first["failover"] == {"enabled": False}
        assert second == UI_SAVED_ROUTING

    @patch("agentcc.services.config_push.push_org_config", return_value=True)
    def test_policy_rank_ignores_name_case(self, mock_push, auth_client, organization):
        _make_config(organization, routing={"strategy": "round_robin"})
        _make_policy(organization, "Zeta", {"strategy": "weighted"})
        _make_policy(organization, "alpha", {"strategy": "fastest"})

        response = auth_client.post("/agentcc/routing-policies/sync/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is True
        assert _pushed_routing(mock_push) == {"strategy": "fastest"}
