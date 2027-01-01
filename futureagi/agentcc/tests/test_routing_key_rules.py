"""Routing keys the gateway stores but does not run: refused when new, kept
when stored, in org configs and in routing policies."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.exceptions import ValidationError

from agentcc.contracts.gateway_admin import RolloutRoutingConfig, RoutingConfig
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.routing_policy import AgentccRoutingPolicy
from agentcc.serializers.routing_policy import AgentccRoutingPolicySerializer
from agentcc.services.config_push import field_input_names
from agentcc.services.org_config_writer import write_config_version
from agentcc.services.routing_key_rules import (
    KEY_SPELLINGS,
    NOT_ENFORCED_KEYS,
    UNSUPPORTED_KEYS,
    UnsupportedRoutingKey,
    check_routing_keys,
    check_routing_policy_keys,
    routing_key_warnings,
)

POLICIES_URL = "/agentcc/routing-policies/"
SYNC = (
    "agentcc.views.routing_policy.AgentccRoutingPolicyViewSet._sync_routing_to_gateway"
)
PUSH = "agentcc.services.config_push.push_org_config"

GROUPS = {"internal": {"models": ["gpt-4o"]}}
OTHER_GROUPS = {"internal": {"models": ["gpt-4o-mini"]}}
MIRROR = {"enabled": True, "rules": [{"source_model": "gpt-4o"}]}
ROUTES = [{"field": "model", "operator": "$eq", "value": "a", "target": "openai"}]

# (spelling, canonical key, a value the contract accepts)
UNSUPPORTED = [
    ("scheduled", "scheduled", {"enabled": True}),
    ("access_groups", "access_groups", GROUPS),
    ("accessGroups", "access_groups", GROUPS),
    ("mirror", "mirror", MIRROR),
]
NOT_ENFORCED = [
    ("conditional_routes", "conditional_routes", ROUTES),
    ("conditionalRoutes", "conditional_routes", ROUTES),
    ("default_model", "default_model", "gpt-4o"),
    ("defaultModel", "default_model", "gpt-4o"),
]


def _top_level(routing):
    return routing


def _in_rollout(routing):
    return {
        "strategy": "round_robin",
        "rollout": {
            "version": "candidate-1",
            "percent": 10,
            "sticky_by": "key",
            "routing": routing,
        },
    }


# Where a key can sit, and the path a refusal or a warning gives it there.
PLACES = [
    pytest.param(_top_level, "routing", id="top-level"),
    pytest.param(_in_rollout, "routing.rollout.routing", id="rollout"),
]


def _config(routing):
    return SimpleNamespace(routing=routing)


def _codes(warnings):
    return [(warning["code"], warning["param"]) for warning in warnings]


def _make_policy(user, **fields):
    values = {
        "organization": user.organization,
        "created_by": user,
        "name": "canary",
        "version": 1,
        "is_active": True,
        "config": {"strategy": "round_robin"},
        **fields,
    }
    return AgentccRoutingPolicy.no_workspace_objects.create(**values)


def _policy_rows(organization):
    return list(
        AgentccRoutingPolicy.no_workspace_objects.filter(organization=organization)
        .order_by("version")
        .values_list("version", "is_active")
    )


@pytest.mark.unit
class TestOrgConfigRoutingKeys:
    @pytest.mark.parametrize("model", [RoutingConfig, RolloutRoutingConfig])
    def test_the_spellings_are_the_ones_the_contract_reads(self, model):
        assert set(KEY_SPELLINGS) == {*UNSUPPORTED_KEYS, *NOT_ENFORCED_KEYS}
        for key, spellings in KEY_SPELLINGS.items():
            assert set(spellings) == field_input_names(model, key)

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    @pytest.mark.parametrize("active", [None, _config({"strategy": "round_robin"})])
    def test_a_new_value_is_refused(self, active, spelling, key, value, place, path):
        with pytest.raises(UnsupportedRoutingKey) as refused:
            check_routing_keys(active, _config(place({spelling: value})))

        assert refused.value.code == "unsupported_routing_key"
        assert refused.value.param == f"{path}.{key}"
        assert str(refused.value).startswith(f"{path}.{key} is not supported")

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize("spelling", ["access_groups", "accessGroups"])
    def test_a_changed_value_is_refused(self, spelling, place, path):
        active = _config(place({"access_groups": GROUPS}))

        with pytest.raises(UnsupportedRoutingKey) as refused:
            check_routing_keys(active, _config(place({spelling: OTHER_GROUPS})))

        assert refused.value.param == f"{path}.access_groups"

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    def test_a_stored_value_is_kept_with_a_warning(
        self, spelling, key, value, place, path
    ):
        stored = place({spelling: value})

        warnings = check_routing_keys(_config(stored), _config(stored))

        assert _codes(warnings) == [("routing_key_ignored", f"{path}.{key}")]

    def test_a_stored_value_may_change_its_spelling(self):
        warnings = check_routing_keys(
            _config({"accessGroups": GROUPS}), _config({"access_groups": GROUPS})
        )

        assert _codes(warnings) == [("routing_key_ignored", "routing.access_groups")]

    def test_a_new_value_beside_the_stored_spelling_is_refused(self):
        # The contract reads access_groups when both are there; the other value
        # would take effect once access_groups is removed.
        active = _config({"access_groups": GROUPS})
        config = _config({"access_groups": GROUPS, "accessGroups": OTHER_GROUPS})

        with pytest.raises(UnsupportedRoutingKey):
            check_routing_keys(active, config)

    def test_a_value_stored_at_the_top_is_new_in_a_rollout(self):
        active = _config({"mirror": MIRROR})
        config = _config({"mirror": MIRROR, **_in_rollout({"mirror": MIRROR})})

        with pytest.raises(UnsupportedRoutingKey) as refused:
            check_routing_keys(active, config)

        assert refused.value.param == "routing.rollout.routing.mirror"

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    @pytest.mark.parametrize("cleared", [None, {}, [], ""])
    def test_a_stored_value_can_be_cleared(
        self, cleared, spelling, key, value, place, path
    ):
        active = _config(place({spelling: value}))

        assert check_routing_keys(active, _config(place({spelling: cleared}))) == []
        assert check_routing_keys(active, _config(place({}))) == []
        assert check_routing_keys(active, _config({})) == []

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), NOT_ENFORCED)
    def test_a_key_not_enforced_yet_is_saved_with_a_warning(
        self, spelling, key, value, place, path
    ):
        assert check_routing_keys(None, _config(place({spelling: value}))) == [
            {
                "code": "routing_key_not_enforced",
                "param": f"{path}.{key}",
                "message": "stored, not enforced in this release",
            }
        ]

    def test_warnings_come_in_a_fixed_order_once_per_key(self):
        routing = {
            "defaultModel": "gpt-4o",
            "default_model": "gpt-4o",
            "mirror": MIRROR,
            **_in_rollout({"default_model": "o3", "scheduled": {"enabled": True}}),
        }

        assert _codes(routing_key_warnings(_config(routing))) == [
            ("routing_key_ignored", "routing.mirror"),
            ("routing_key_not_enforced", "routing.default_model"),
            ("routing_key_ignored", "routing.rollout.routing.scheduled"),
            ("routing_key_not_enforced", "routing.rollout.routing.default_model"),
        ]

    @pytest.mark.parametrize(
        "routing",
        [
            None,
            [],
            {"rollout": None},
            {"rollout": "x"},
            {"rollout": {"routing": None}},
            {"rollout": {"routing": ["mirror"]}},
        ],
    )
    def test_routing_of_another_shape_is_left_to_the_contract(self, routing):
        assert check_routing_keys(None, _config(routing)) == []


@pytest.mark.integration
@pytest.mark.django_db
class TestOrgConfigWriter:
    def test_a_new_rollout_value_writes_no_version(self, organization):
        with patch(PUSH, return_value=True) as push:
            with pytest.raises(UnsupportedRoutingKey) as refused:
                write_config_version(
                    organization, {"routing": _in_rollout({"accessGroups": GROUPS})}
                )

        assert refused.value.param == "routing.rollout.routing.access_groups"
        assert not AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        ).exists()
        push.assert_not_called()

    def test_a_stored_rollout_value_is_kept_then_cleared(self, organization):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            routing=_in_rollout({"accessGroups": GROUPS}),
        )
        ignored = ("routing_key_ignored", "routing.rollout.routing.access_groups")

        with patch(PUSH, return_value=True):
            kept, warnings = write_config_version(
                organization, {"cache": {"enabled": True, "default_ttl": 60}}
            )
            assert kept.version == 2
            assert kept.routing["rollout"]["routing"] == {"accessGroups": GROUPS}
            assert ignored in [(w["code"], w.get("param")) for w in warnings]

            cleared, warnings = write_config_version(
                organization,
                {"routing": {"rollout": {"routing": {"accessGroups": None}}}},
            )

        assert cleared.version == 3
        assert cleared.routing["rollout"]["routing"] == {}
        assert ignored not in [(w["code"], w.get("param")) for w in warnings]


@pytest.mark.unit
class TestRoutingPolicyKeys:
    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    def test_an_unsupported_key_is_refused(self, spelling, key, value, place, path):
        with pytest.raises(UnsupportedRoutingKey) as refused:
            check_routing_policy_keys(place({spelling: value}))

        assert refused.value.param == f"{path}.{key}"
        assert "Remove it from the policy" in str(refused.value)

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), NOT_ENFORCED)
    def test_a_key_not_enforced_yet_gives_a_warning(
        self, spelling, key, value, place, path
    ):
        warnings = check_routing_policy_keys(place({spelling: value}))

        assert _codes(warnings) == [("routing_key_not_enforced", f"{path}.{key}")]

    def test_an_empty_value_is_allowed(self):
        assert check_routing_policy_keys({"mirror": {}, "access_groups": {}}) == []

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    def test_the_serializer_refuses_with_the_code(
        self, spelling, key, value, place, path
    ):
        serializer = AgentccRoutingPolicySerializer()

        with pytest.raises(ValidationError) as refused:
            serializer.validate_config(place({spelling: value}))

        assert refused.value.get_codes() == ["unsupported_routing_key"]
        assert serializer.unsupported_key.param == f"{path}.{key}"


@pytest.mark.integration
@pytest.mark.api
class TestRoutingPolicyApi:
    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    def test_create_refuses_an_unsupported_key(
        self, auth_client, user, spelling, key, value, place, path
    ):
        _make_policy(user)

        with patch(SYNC, return_value=True) as sync:
            response = auth_client.post(
                POLICIES_URL,
                {"name": "canary", "config": place({spelling: value})},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        body = response.json()
        assert body["code"] == "unsupported_routing_key"
        assert body["param"] == f"{path}.{key}"
        assert f"{path}.{key}" in body["message"]
        # The version before it stays active.
        assert _policy_rows(user.organization) == [(1, True)]
        sync.assert_not_called()

    def test_another_refusal_names_no_param(self, auth_client, user):
        response = auth_client.post(
            POLICIES_URL, {"name": "canary", "config": ["x"]}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "param" not in response.json()

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), NOT_ENFORCED)
    def test_create_returns_the_warnings(
        self, auth_client, user, spelling, key, value, place, path
    ):
        config = place({spelling: value})

        with patch(SYNC, return_value=True):
            response = auth_client.post(
                POLICIES_URL, {"name": "canary", "config": config}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["config"] == config
        assert result["gateway_synced"] is True
        assert result["warnings"] == [
            {
                "code": "routing_key_not_enforced",
                "param": f"{path}.{key}",
                "message": "stored, not enforced in this release",
            }
        ]

    def test_create_without_such_a_key_returns_no_warnings(self, auth_client, user):
        with patch(SYNC, return_value=True):
            response = auth_client.post(
                POLICIES_URL,
                {"name": "canary", "config": {"strategy": "fastest"}},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert "warnings" not in response.json()["result"]

    def test_a_policy_that_holds_the_key_can_be_replaced_without_it(
        self, auth_client, user
    ):
        _make_policy(user, config={"strategy": "fastest", "access_groups": GROUPS})

        with patch(SYNC, return_value=True):
            response = auth_client.post(
                POLICIES_URL,
                {"name": "canary", "config": {"strategy": "fastest"}},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert _policy_rows(user.organization) == [(1, False), (2, True)]

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    def test_a_stored_version_still_activates(
        self, auth_client, user, spelling, key, value, place, path
    ):
        config = place({spelling: value})
        stored = _make_policy(user, config=config, is_active=False)
        _make_policy(user, version=2)

        with patch(SYNC, return_value=True) as sync:
            response = auth_client.post(f"{POLICIES_URL}{stored.id}/activate/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["config"] == config
        assert _policy_rows(user.organization) == [(1, True), (2, False)]
        sync.assert_called_once()

    def test_a_stored_version_still_syncs(self, auth_client, user):
        _make_policy(user, config={"access_groups": GROUPS, "mirror": MIRROR})

        response = auth_client.post(f"{POLICIES_URL}sync/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["synced"] is True
