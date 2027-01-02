"""Routing keys the gateway stores but does not run: refused when new, kept
when stored, in org configs and in routing policies."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.exceptions import ValidationError

from accounts.services.sos_service import start_sos_session
from agentcc.contracts.gateway_admin import RolloutRoutingConfig, RoutingConfig
from agentcc.models import AgentccHeldRequestTags
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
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
from agentcc.tests.test_mcp_console_server_token import (
    BEARER,
    NEW_TOKEN,
    SERVER,
    TOKEN,
    _credentials,
)
from tfc.tests.sign_in import SignedInClient

UPDATE_URL = "/agentcc/gateways/default/update-config/"
CONFIGS_URL = "/agentcc/org-configs/"
both_saves = pytest.mark.parametrize(
    "url", [UPDATE_URL, CONFIGS_URL], ids=["update-config", "org-configs"]
)
UPDATE_PUSH = "agentcc.views.gateway.push_org_config"
CONFIGS_VIEW = "agentcc.views.org_config.AgentccOrgConfigViewSet"
POLICIES_URL = "/agentcc/routing-policies/"
SYNC = (
    "agentcc.views.routing_policy.AgentccRoutingPolicyViewSet._sync_routing_to_gateway"
)
PUSH = "agentcc.services.config_push.push_org_config"
PURGE = "agentcc.services.gateway_admin.mcp_credentials.purge"
START_TASK = "tfc.temporal.drop_in.runner.start_activity"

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


def _in_idle_rollout(routing):
    staged = _in_rollout(routing)
    return {**staged, "rollout": {**staged["rollout"], "percent": 0}}


SAVE_PLACES = [
    *PLACES,
    pytest.param(_in_idle_rollout, "routing.rollout.routing", id="rollout-at-0"),
]

# (spelling, canonical key, stored value, another value)
CHANGED = [
    ("scheduled", "scheduled", {"enabled": True}, {"enabled": False}),
    ("access_groups", "access_groups", GROUPS, OTHER_GROUPS),
    ("accessGroups", "access_groups", GROUPS, OTHER_GROUPS),
    ("mirror", "mirror", MIRROR, {"enabled": False}),
]

# (key, stored value, sent value): equal in Python, but not the same JSON. The
# contract accepts each sent value.
OTHER_JSON_TYPE = [
    pytest.param("scheduled", {"enabled": True}, {"enabled": 1}, id="true-to-1"),
    pytest.param("scheduled", {"enabled": 1}, {"enabled": True}, id="1-to-true"),
    pytest.param("scheduled", {"enabled": False}, {"enabled": 0}, id="false-to-0"),
    pytest.param("scheduled", {"enabled": 0}, {"enabled": False}, id="0-to-false"),
    pytest.param(
        "mirror",
        {"rules": [{"sample_rate": True}]},
        {"rules": [{"sample_rate": 1}]},
        id="true-to-1-in-a-list",
    ),
    pytest.param(
        "mirror",
        {"rules": [{"sample_rate": False}]},
        {"rules": [{"sample_rate": 0}]},
        id="false-to-0-in-a-list",
    ),
]


def _config(routing):
    return SimpleNamespace(routing=routing)


def _codes(warnings):
    return [(warning["code"], warning["param"]) for warning in warnings]


def _ignored(param):
    return {
        "code": "routing_key_ignored",
        "param": param,
        "message": "stored, not supported; ignored",
    }


def _not_enforced(param):
    return {
        "code": "routing_key_not_enforced",
        "param": param,
        "message": "stored, not enforced in this release",
    }


def _refusal(param):
    """The whole 400 body of a save that is refused for ``param``."""
    reason = (
        f"{param} is not supported by the gateway, so a new or changed value "
        "cannot be saved. Remove it, or keep the value the active version already "
        "holds."
    )
    message = f"routing: {reason}"
    return {
        "status": False,
        "type": "validation_error",
        "code": "unsupported_routing_key",
        "param": param,
        "attr": "routing",
        "details": {"routing": [reason]},
        "message": message,
        "detail": message,
        "error": message,
        "result": message,
    }


def _store(organization, version=1, is_active=True, **fields):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=version, is_active=is_active, **fields
    )


def _rows(organization):
    """Every column of every config version, to show that nothing was written."""
    return list(
        AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
        .order_by("version")
        .values()
    )


def _versions(organization):
    return [(row["version"], row["is_active"]) for row in _rows(organization)]


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _save(client, url, routing, **fields):
    return client.post(url, {"routing": routing, **fields}, format="json")


def _saved(response):
    assert response.status_code == status.HTTP_200_OK, response.json()
    return response.json()["result"]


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

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(
        ("stored", "sent"),
        [
            pytest.param(
                {"access_groups": GROUPS, "accessGroups": OTHER_GROUPS},
                {"access_groups": OTHER_GROUPS, "accessGroups": GROUPS},
                id="swapped",
            ),
            pytest.param(
                {"access_groups": GROUPS, "accessGroups": OTHER_GROUPS},
                {"accessGroups": OTHER_GROUPS},
                id="only-the-hidden-one",
            ),
            pytest.param(
                {"access_groups": GROUPS, "accessGroups": OTHER_GROUPS},
                {"access_groups": OTHER_GROUPS},
                id="the-hidden-one-renamed",
            ),
            pytest.param(
                {"access_groups": {}, "accessGroups": OTHER_GROUPS},
                {"accessGroups": OTHER_GROUPS},
                id="hidden-by-an-empty-one",
            ),
            pytest.param(
                {"access_groups": None, "accessGroups": OTHER_GROUPS},
                {"accessGroups": OTHER_GROUPS},
                id="hidden-by-null",
            ),
            pytest.param(
                {"access_groups": GROUPS, "accessGroups": OTHER_GROUPS},
                {"access_groups": GROUPS, "accessGroups": {"new": {"models": ["o3"]}}},
                id="a-new-hidden-one",
            ),
        ],
    )
    def test_a_hidden_stored_value_cannot_take_effect(self, stored, sent, place, path):
        with pytest.raises(UnsupportedRoutingKey) as refused:
            check_routing_keys(_config(place(stored)), _config(place(sent)))

        assert refused.value.param == f"{path}.access_groups"

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(
        ("sent", "warns"),
        [
            pytest.param(
                {"access_groups": GROUPS, "accessGroups": OTHER_GROUPS},
                True,
                id="unchanged",
            ),
            pytest.param({"access_groups": GROUPS}, True, id="only-the-one-read"),
            pytest.param({"accessGroups": GROUPS}, True, id="the-one-read-renamed"),
            pytest.param({}, False, id="both-removed"),
            pytest.param(
                {"access_groups": None, "accessGroups": {}}, False, id="both-cleared"
            ),
        ],
    )
    def test_two_stored_spellings_may_stay_or_be_cleared(
        self, sent, warns, place, path
    ):
        stored = {"access_groups": GROUPS, "accessGroups": OTHER_GROUPS}

        warnings = check_routing_keys(_config(place(stored)), _config(place(sent)))

        assert warnings == ([_ignored(f"{path}.access_groups")] if warns else [])

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(
        ("stored", "sent"),
        [
            pytest.param(True, 1, id="true-to-1"),
            pytest.param(1, True, id="1-to-true"),
            pytest.param(False, 0, id="false-to-0"),
            pytest.param(0, False, id="0-to-false"),
            pytest.param(True, 1.0, id="true-to-1.0"),
            pytest.param([True], [1], id="list-true-to-1"),
            pytest.param([1], [True], id="list-1-to-true"),
            pytest.param([{"on": [False]}], [{"on": [0]}], id="deeper"),
        ],
    )
    def test_a_bool_and_a_number_are_different_values(self, stored, sent, place, path):
        active = _config(place({"mirror": {"rules": stored}}))

        with pytest.raises(UnsupportedRoutingKey) as refused:
            check_routing_keys(active, _config(place({"mirror": {"rules": sent}})))

        assert refused.value.param == f"{path}.mirror"
        assert check_routing_keys(active, active) == [_ignored(f"{path}.mirror")]

    @pytest.mark.parametrize(("place", "path"), PLACES)
    def test_a_hidden_value_of_another_type_cannot_take_effect(self, place, path):
        # Both values are stored, so only the one the contract reads differs.
        hidden = {"accessGroups": {"a": [1]}}
        active = _config(place({"access_groups": {"a": [True]}, **hidden}))

        with pytest.raises(UnsupportedRoutingKey) as refused:
            check_routing_keys(active, _config(place(hidden)))

        assert refused.value.param == f"{path}.access_groups"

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


@pytest.fixture
def pushed():
    """The push to the gateway, of both save routes and of ``activate``."""
    push = MagicMock(return_value=True)
    with (
        patch(UPDATE_PUSH, push),
        patch(f"{CONFIGS_VIEW}._push_config_to_gateway", push),
    ):
        yield push


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigSaves:
    @both_saves
    @pytest.mark.parametrize(("place", "path"), SAVE_PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    def test_a_new_value_is_refused(
        self,
        auth_client,
        organization,
        pushed,
        url,
        spelling,
        key,
        value,
        place,
        path,
    ):
        _store(organization, routing={"strategy": "round_robin"})
        before = _rows(organization)

        response = _save(auth_client, url, place({spelling: value}))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal(f"{path}.{key}")
        assert _rows(organization) == before
        pushed.assert_not_called()

    @both_saves
    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "stored", "sent"), CHANGED)
    def test_a_changed_value_is_refused(
        self,
        auth_client,
        organization,
        pushed,
        url,
        spelling,
        key,
        stored,
        sent,
        place,
        path,
    ):
        _store(organization, routing=place({spelling: stored}))
        before = _rows(organization)

        response = _save(auth_client, url, place({spelling: sent}))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal(f"{path}.{key}")
        assert _rows(organization) == before
        pushed.assert_not_called()

    @both_saves
    @pytest.mark.parametrize(("place", "path"), SAVE_PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), NOT_ENFORCED)
    def test_a_key_not_enforced_yet_is_saved_with_a_warning(
        self,
        auth_client,
        organization,
        pushed,
        url,
        spelling,
        key,
        value,
        place,
        path,
    ):
        _store(organization, routing={"strategy": "round_robin"})
        routing = {"strategy": "round_robin", **place({spelling: value})}

        result = _saved(_save(auth_client, url, routing))

        assert result["warnings"] == [_not_enforced(f"{path}.{key}")]
        assert result["gateway_synced"] is True
        assert "gateway_warning" not in result
        assert _versions(organization) == [(1, False), (2, True)]
        assert _active(organization).routing == routing
        pushed.assert_called_once()

    @both_saves
    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    def test_a_stored_value_is_kept_with_a_warning(
        self,
        auth_client,
        organization,
        pushed,
        url,
        spelling,
        key,
        value,
        place,
        path,
    ):
        routing = place({spelling: value})
        _store(organization, routing=routing)

        result = _saved(_save(auth_client, url, routing))

        assert result["warnings"] == [_ignored(f"{path}.{key}")]
        assert _versions(organization) == [(1, False), (2, True)]
        assert _active(organization).routing == routing
        pushed.assert_called_once()

    @both_saves
    def test_warnings_come_in_a_fixed_order_once_per_key(
        self, auth_client, organization, pushed, url
    ):
        routing = {
            "defaultModel": "gpt-4o",
            "default_model": "gpt-4o",
            "mirror": MIRROR,
            **_in_rollout(
                {
                    "default_model": "o3",
                    "conditionalRoutes": ROUTES,
                    "accessGroups": GROUPS,
                    "access_groups": GROUPS,
                    "scheduled": {"enabled": True},
                }
            ),
        }
        _store(organization, routing=routing)

        result = _saved(_save(auth_client, url, routing))

        assert result["warnings"] == [
            _ignored("routing.mirror"),
            _not_enforced("routing.default_model"),
            _ignored("routing.rollout.routing.scheduled"),
            _ignored("routing.rollout.routing.access_groups"),
            _not_enforced("routing.rollout.routing.conditional_routes"),
            _not_enforced("routing.rollout.routing.default_model"),
        ]

    @both_saves
    def test_the_first_refused_key_is_named(
        self, auth_client, organization, pushed, url
    ):
        routing = {
            **_in_rollout({"scheduled": {"enabled": True}}),
            "mirror": MIRROR,
            "accessGroups": GROUPS,
        }

        response = _save(auth_client, url, routing)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal("routing.access_groups")

    @both_saves
    def test_a_value_moved_into_a_rollout_is_refused(
        self, auth_client, organization, pushed, url
    ):
        _store(organization, routing={"mirror": MIRROR})
        before = _rows(organization)

        response = _save(
            auth_client, url, {"mirror": None, **_in_rollout({"mirror": MIRROR})}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal("routing.rollout.routing.mirror")
        assert _rows(organization) == before

    @both_saves
    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("key", "stored", "sent"), OTHER_JSON_TYPE)
    def test_a_bool_and_a_number_are_different_values(
        self, auth_client, organization, pushed, url, key, stored, sent, place, path
    ):
        _store(organization, routing=place({key: stored}))
        before = _rows(organization)

        response = _save(auth_client, url, place({key: sent}))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal(f"{path}.{key}")
        assert _rows(organization) == before
        pushed.assert_not_called()

    @both_saves
    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize("enabled", [True, False, 1, 0])
    def test_an_unchanged_bool_or_number_is_kept(
        self, auth_client, organization, pushed, url, enabled, place, path
    ):
        routing = place({"scheduled": {"enabled": enabled}})
        _store(organization, routing=routing)

        result = _saved(_save(auth_client, url, routing))

        assert result["warnings"] == [_ignored(f"{path}.scheduled")]
        assert _versions(organization) == [(1, False), (2, True)]
        # As JSON text, because True == 1 in Python.
        saved = _active(organization).routing
        assert json.dumps(saved, sort_keys=True) == json.dumps(routing, sort_keys=True)
        pushed.assert_called_once()

    @both_saves
    @pytest.mark.parametrize(("place", "path"), PLACES)
    def test_swapped_spellings_are_refused(
        self, auth_client, organization, pushed, url, place, path
    ):
        stored = place({"access_groups": GROUPS, "accessGroups": OTHER_GROUPS})
        _store(organization, routing=stored)
        before = _rows(organization)

        response = _save(
            auth_client,
            url,
            place({"access_groups": OTHER_GROUPS, "accessGroups": GROUPS}),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal(f"{path}.access_groups")
        assert _rows(organization) == before
        pushed.assert_not_called()

        kept = _saved(_save(auth_client, url, stored))
        assert kept["warnings"] == [_ignored(f"{path}.access_groups")]

    @pytest.mark.parametrize(("place", "path"), PLACES)
    def test_a_patch_cannot_uncover_the_other_spelling(
        self, auth_client, organization, pushed, place, path
    ):
        _store(
            organization,
            routing=place({"access_groups": GROUPS, "accessGroups": OTHER_GROUPS}),
        )
        before = _rows(organization)

        response = _save(auth_client, UPDATE_URL, place({"access_groups": None}))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal(f"{path}.access_groups")
        assert _rows(organization) == before
        pushed.assert_not_called()

    @both_saves
    def test_a_first_version_is_checked(self, auth_client, organization, pushed, url):
        response = _save(auth_client, url, {"mirror": MIRROR})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal("routing.mirror")
        assert _rows(organization) == []
        pushed.assert_not_called()

        result = _saved(_save(auth_client, url, {"defaultModel": "gpt-4o"}))
        assert result["warnings"] == [_not_enforced("routing.default_model")]
        assert _versions(organization) == [(1, True)]

    @both_saves
    def test_the_active_version_counts_not_the_newest(
        self, auth_client, organization, pushed, url
    ):
        _store(organization, version=1, routing={"access_groups": GROUPS})
        _store(organization, version=3, is_active=False, routing={"mirror": MIRROR})
        before = _rows(organization)

        response = _save(auth_client, url, {"access_groups": GROUPS, "mirror": MIRROR})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal("routing.mirror")
        assert _rows(organization) == before

        result = _saved(_save(auth_client, url, {"access_groups": GROUPS}))
        assert result["warnings"] == [_ignored("routing.access_groups")]
        assert _versions(organization) == [(1, False), (3, False), (4, True)]

    def test_a_patch_of_part_of_a_value_is_checked_as_merged(
        self, auth_client, organization, pushed
    ):
        _store(organization, routing={"mirror": MIRROR})
        before = _rows(organization)

        response = _save(auth_client, UPDATE_URL, {"mirror": {"enabled": False}})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal("routing.mirror")
        assert _rows(organization) == before

        # A part that is stored already, and an empty one, change nothing.
        for part in ({"enabled": True}, {}):
            result = _saved(_save(auth_client, UPDATE_URL, {"mirror": part}))
            assert result["warnings"] == [_ignored("routing.mirror")]
            assert _active(organization).routing == {"mirror": MIRROR}

    def test_a_patch_of_another_section_keeps_the_value(
        self, auth_client, organization, pushed
    ):
        _store(organization, routing={"mirror": MIRROR})

        response = auth_client.post(
            UPDATE_URL, {"cache": {"enabled": True, "default_ttl": 60}}, format="json"
        )

        assert _saved(response)["warnings"] == [_ignored("routing.mirror")]
        assert _active(organization).routing == {"mirror": MIRROR}

    @pytest.mark.parametrize("body", [{}, {"routing": {"strategy": "fastest"}}])
    def test_a_whole_version_without_the_value_clears_it(
        self, auth_client, organization, pushed, body
    ):
        _store(organization, routing={"mirror": MIRROR, "default_model": "gpt-4o"})

        result = _saved(auth_client.post(CONFIGS_URL, body, format="json"))

        assert "warnings" not in result
        assert _versions(organization) == [(1, False), (2, True)]
        assert _active(organization).routing == body.get("routing", {})

    @both_saves
    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    def test_a_stored_value_can_be_cleared_with_null(
        self,
        auth_client,
        organization,
        pushed,
        url,
        spelling,
        key,
        value,
        place,
        path,
    ):
        _store(organization, routing=place({spelling: value}))

        result = _saved(_save(auth_client, url, place({spelling: None})))

        assert "warnings" not in result
        assert routing_key_warnings(_active(organization)) == []
        pushed.assert_called_once()

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize(("spelling", "key", "value"), UNSUPPORTED)
    def test_a_whole_version_can_hold_an_empty_value(
        self, auth_client, organization, pushed, spelling, key, value, place, path
    ):
        _store(organization, routing=place({spelling: value}))
        routing = place({spelling: {}})

        result = _saved(_save(auth_client, CONFIGS_URL, routing))

        assert "warnings" not in result
        assert _active(organization).routing == routing

    @pytest.mark.parametrize(("place", "path"), PLACES)
    @pytest.mark.parametrize("cleared", [None, {}], ids=["null", "empty"])
    def test_a_whole_version_can_clear_one_spelling_beside_the_other(
        self, auth_client, organization, pushed, cleared, place, path
    ):
        stored = {"access_groups": GROUPS, "accessGroups": OTHER_GROUPS}
        _store(organization, routing=place(stored))
        routing = place({"access_groups": cleared, "accessGroups": OTHER_GROUPS})

        result = _saved(_save(auth_client, CONFIGS_URL, routing))

        # The contract reads the cleared one; the other is only stored.
        assert result["warnings"] == [_ignored(f"{path}.access_groups")]
        assert _versions(organization) == [(1, False), (2, True)]
        assert _active(organization).routing == routing
        pushed.assert_called_once()

        # Leaving the cleared one out would put the other into effect.
        before = _rows(organization)
        response = _save(
            auth_client, CONFIGS_URL, place({"accessGroups": OTHER_GROUPS})
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal(f"{path}.access_groups")
        assert _rows(organization) == before
        pushed.assert_called_once()

    @both_saves
    @pytest.mark.parametrize(
        ("routing", "reason"),
        [
            pytest.param({"mirror": "on"}, "routing.mirror", id="shape"),
            pytest.param(
                {"mirror": {"rules": [{"sample_rate": "NaN"}]}},
                "not finite",
                id="not-finite",
            ),
            pytest.param(
                {
                    "mirror": MIRROR,
                    "rollout": {
                        "version": "candidate-1",
                        "percent": 10,
                        "sticky_by": "key",
                        "routing": {},
                        "managed_models": {"upstream_keys": {"openai": "synthetic"}},
                    },
                },
                "cannot be saved in an org config",
                id="secret",
            ),
        ],
    )
    def test_another_refusal_comes_first_and_names_no_param(
        self, auth_client, organization, pushed, url, routing, reason
    ):
        _store(organization, routing={"strategy": "round_robin"})
        before = _rows(organization)

        response = _save(auth_client, url, routing)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        body = response.json()
        assert reason in body["message"]
        assert body["code"] != "unsupported_routing_key"
        assert "param" not in body
        assert _rows(organization) == before
        pushed.assert_not_called()

    def test_a_section_changed_since_it_was_read_is_a_conflict(
        self, auth_client, organization, pushed
    ):
        _store(organization, is_active=False, routing={"strategy": "round_robin"})
        _store(organization, version=2, routing={"strategy": "fastest"})
        before = _rows(organization)

        response = _save(
            auth_client, UPDATE_URL, {"mirror": MIRROR}, expected_version=1
        )

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        assert response.json()["code"] == "conflict"
        assert "param" not in response.json()
        assert _rows(organization) == before
        pushed.assert_not_called()

    @both_saves
    def test_a_refusal_undoes_the_rest_of_the_save(
        self,
        auth_client,
        organization,
        pushed,
        url,
        django_capture_on_commit_callbacks,
    ):
        _store(organization, routing={"strategy": "round_robin"})
        before = _rows(organization)
        policies = AgentccGuardrailPolicy.no_workspace_objects.filter(
            organization=organization
        )
        held_tags = AgentccHeldRequestTags.objects.filter(organization=organization)
        others = {
            "guardrails": {
                "checks": {"secret-detection": {"enabled": True, "action": "block"}}
            },
            "budgets": {"tags": {"season:winter": {"limit": 5, "hard": True}}},
        }

        with django_capture_on_commit_callbacks() as callbacks:
            response = _save(auth_client, url, {"mirror": MIRROR}, **others)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == _refusal("routing.mirror")
        assert callbacks == []
        assert _rows(organization) == before
        assert not policies.exists()
        assert not held_tags.exists()
        pushed.assert_not_called()

        # The same save without the key writes all of it.
        _saved(_save(auth_client, url, {"strategy": "fastest"}, **others))
        assert _versions(organization) == [(1, False), (2, True)]
        assert policies.exists()
        assert held_tags.exists()
        pushed.assert_called_once()

    @both_saves
    def test_a_refusal_leaves_the_credential_vault_as_it_was(
        self,
        auth_client,
        user,
        pushed,
        url,
        django_capture_on_commit_callbacks,
    ):
        organization = user.organization
        replaced = {"type": "bearer", "token": NEW_TOKEN}

        def save(routing, servers):
            return _save(
                auth_client, url, routing, mcp={"enabled": True, "servers": servers}
            )

        stored = {"tools": {**SERVER, "auth": BEARER}}
        # One stored token is replaced and another server gets its first one.
        edit = {
            "tools": {**SERVER, "auth": replaced},
            "other": {**SERVER, "auth": BEARER},
        }
        with patch(PURGE, return_value=True) as purge, patch(START_TASK) as start_task:
            with django_capture_on_commit_callbacks(execute=True):
                _saved(save({"strategy": "round_robin"}, stored))
            before = _rows(organization)
            vault = list(_credentials(user).order_by("pk").values())
            assert [row["server_id"] for row in vault] == ["tools"]
            for spy in (pushed, purge, start_task):
                spy.reset_mock()

            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                response = save({"mirror": MIRROR}, edit)

            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert response.json() == _refusal("routing.mirror")
            for token in (TOKEN, NEW_TOKEN):
                assert (token in response.content.decode()) is False
            assert callbacks == []
            assert (_rows(organization) == before) is True
            after = list(_credentials(user).order_by("pk").values())
            assert (after == vault) is True
            pushed.assert_not_called()
            purge.assert_not_called()
            start_task.assert_not_called()

            # The same save without the key writes both, and tells the gateway
            # to drop the replaced token.
            with django_capture_on_commit_callbacks(execute=True):
                _saved(save({"strategy": "fastest"}, edit))

        versions = _credentials(user).values_list("server_id", "version")
        assert dict(versions) == {"tools": 2, "other": 1}
        assert _versions(organization) == [(1, False), (2, True)]
        pushed.assert_called_once()
        purge.assert_called_once()

    @both_saves
    def test_a_save_without_such_a_key_returns_no_warnings(
        self, auth_client, organization, pushed, url
    ):
        _store(organization, routing={"strategy": "round_robin"})

        result = _saved(_save(auth_client, url, {"strategy": "fastest"}))

        assert "warnings" not in result
        assert result["gateway_synced"] is True
        assert _versions(organization) == [(1, False), (2, True)]

    @both_saves
    def test_the_warnings_stand_beside_the_sync_warning(
        self, auth_client, organization, pushed, url
    ):
        pushed.return_value = False

        result = _saved(_save(auth_client, url, {"default_model": "gpt-4o"}))

        assert result["gateway_synced"] is False
        assert result["gateway_warning"]
        assert result["warnings"] == [_not_enforced("routing.default_model")]
        assert _versions(organization) == [(1, True)]


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigActivation:
    ROUTING = {"mirror": MIRROR, **_in_rollout({"defaultModel": "gpt-4o"})}
    WARNINGS = [
        _ignored("routing.mirror"),
        _not_enforced("routing.rollout.routing.default_model"),
    ]

    def test_a_stored_version_activates_with_the_warnings(
        self, auth_client, organization, pushed
    ):
        older = _store(organization, is_active=False, routing=self.ROUTING)
        _store(organization, version=2)

        result = _saved(auth_client.post(f"{CONFIGS_URL}{older.id}/activate/"))

        assert result["warnings"] == self.WARNINGS
        assert result["gateway_synced"] is True
        assert _versions(organization) == [(1, True), (2, False)]
        assert _active(organization).routing == self.ROUTING
        pushed.assert_called_once()

    def test_a_restored_copy_returns_the_warnings(
        self, auth_client, organization, pushed
    ):
        caps = {
            "enabled": True,
            "admission_caps_enabled": True,
            "fail_mode": "closed",
            "no_max_tokens": "clamp",
            "key_ids": {"key_a1": {"limit": 2, "period": "daily"}},
        }
        older = _store(
            organization, is_active=False, routing=self.ROUTING, budgets=caps
        )
        _store(organization, version=2, budgets={"enabled": True, "org_limit": 100})

        result = _saved(auth_client.post(f"{CONFIGS_URL}{older.id}/activate/"))

        assert result["version"] == 3
        assert result["warnings"] == self.WARNINGS
        assert _versions(organization) == [(1, False), (2, False), (3, True)]
        assert _active(organization).routing == self.ROUTING

    def test_the_active_version_returns_the_warnings(
        self, auth_client, organization, pushed
    ):
        active = _store(organization, routing=self.ROUTING)
        before = _rows(organization)

        result = _saved(auth_client.post(f"{CONFIGS_URL}{active.id}/activate/"))

        assert result["warnings"] == self.WARNINGS
        assert _rows(organization) == before
        pushed.assert_not_called()

    def test_a_version_another_request_activated_returns_the_warnings(
        self, auth_client, organization, pushed
    ):
        # As read before the other request: not active yet.
        read = _store(organization, routing=self.ROUTING)
        read.is_active = False
        read.routing = {}
        before = _rows(organization)

        with patch(f"{CONFIGS_VIEW}.get_object", return_value=read):
            response = auth_client.post(f"{CONFIGS_URL}{read.id}/activate/")

        assert _saved(response)["warnings"] == self.WARNINGS
        assert _rows(organization) == before
        pushed.assert_not_called()

    def test_a_version_without_such_a_key_returns_no_warnings(
        self, auth_client, organization, pushed
    ):
        older = _store(organization, is_active=False, routing={"strategy": "fastest"})
        _store(organization, version=2, routing=self.ROUTING)

        # Once when it is put back, and once when it is active already.
        for _ in range(2):
            result = _saved(auth_client.post(f"{CONFIGS_URL}{older.id}/activate/"))
            assert "warnings" not in result


@pytest.mark.django_db
@pytest.mark.api
def test_a_support_session_reads_but_does_not_save(user, workspace, pushed):
    organization = user.organization
    stored = _store(organization, routing={"mirror": MIRROR})
    older = _store(organization, version=2, is_active=False)
    before = _rows(organization)
    access = start_sos_session(user, source="test")["access"]
    support = SignedInClient()
    support.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    read = _saved(support.get(f"{CONFIGS_URL}{stored.id}/"))
    assert read["routing"] == {"mirror": MIRROR}

    for response in (
        _save(support, UPDATE_URL, {"mirror": MIRROR}),
        _save(support, CONFIGS_URL, {"mirror": MIRROR}),
        support.post(f"{CONFIGS_URL}{older.id}/activate/", {}, format="json"),
    ):
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert response.json()["code"] == "support_session"
    assert _rows(organization) == before
    pushed.assert_not_called()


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

    @pytest.mark.parametrize(
        ("fields", "code", "reason"),
        [
            pytest.param(
                {"name": ""}, "blank", "This field may not be blank.", id="blank-name"
            ),
            pytest.param({}, "required", "This field is required.", id="no-name"),
        ],
    )
    def test_a_refused_name_comes_first_and_names_no_param(
        self, auth_client, user, fields, code, reason
    ):
        with patch(SYNC, return_value=True) as sync:
            response = auth_client.post(
                POLICIES_URL, {**fields, "config": {"mirror": MIRROR}}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        body = response.json()
        assert body["code"] == code
        assert body["attr"] == "name"
        assert "param" not in body
        # Both fields keep their own reason.
        assert body["details"] == {
            "name": [reason],
            "config": [
                "routing.mirror is not supported by the gateway, so a routing policy "
                "cannot set it. Remove it from the policy.",
            ],
        }
        assert _policy_rows(user.organization) == []
        sync.assert_not_called()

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
