"""A key budget that no gateway key matches: it stays as it is, stops no other save, and
the answer says that it is not in force."""

from unittest.mock import patch

import pytest

from agentcc.models import AgentccAPIKey, AgentccOrgConfig

GATEWAY = "/agentcc/gateways/default/"
CONFIGS = "/agentcc/org-configs/"
ORG_LIMIT = {"limit": 50, "on_exceed": "block"}


@pytest.fixture(autouse=True)
def pushed():
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        yield


@pytest.fixture
def key(organization):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        name="live-key",
        gateway_key_id="gw_live",
        key_prefix="sk-live",
        status="active",
    )


@pytest.fixture(params=["id", "key_prefix", "deleted"])
def old(request, organization, key):
    """The name a budget is stored under: as v1.68 took it, or of a deleted key."""
    name = (
        "gone-key" if request.param == "deleted" else str(getattr(key, request.param))
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        budgets={
            "enabled": True,
            "keys": {name: {"limit": 10}, "live-key": {"limit": 20}},
        },
    )
    return name


def _budgets(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    ).budgets


def _set(client, level, config):
    return client.post(
        GATEWAY + "set-budget/", {"level": level, "config": config}, format="json"
    )


def _patch(client, budgets):
    return client.post(GATEWAY + "update-config/", {"budgets": budgets}, format="json")


def _whole(client, budgets):
    return client.post(CONFIGS, {"budgets": budgets}, format="json")


@pytest.mark.django_db
class TestAnOldEntryStopsNoOtherSave:
    @pytest.mark.parametrize("route", ["set-budget", "update-config", "whole version"])
    def test_another_budget_is_saved_and_the_old_one_is_named(
        self, auth_client, organization, old, route
    ):
        before = _budgets(organization)
        if route == "set-budget":
            answer = _set(auth_client, "org_limit", ORG_LIMIT)
        elif route == "update-config":
            answer = _patch(auth_client, {"org_limit": ORG_LIMIT})
        else:
            answer = _whole(auth_client, {**before, "org_limit": ORG_LIMIT})

        assert answer.status_code == 200, answer.json()
        after = _budgets(organization)
        assert after["org_limit"]["limit"] == 50
        assert after["keys"] == before["keys"]
        said = answer.json()["result"]["budget_warning"]
        assert said.startswith("Not in force")
        assert old in said
        assert "live-key" not in said

    def test_the_budget_of_a_live_key_is_changed_beside_it(
        self, auth_client, organization, old
    ):
        answer = _patch(auth_client, {"keys": {"live-key": {"limit": 21}}})
        assert answer.status_code == 200, answer.json()
        assert _budgets(organization)["keys"] == {
            old: {"limit": 10},
            "live-key": {"limit": 21},
        }

    def test_it_can_be_removed_and_nothing_is_said_any_more(
        self, auth_client, organization, old
    ):
        answer = _patch(auth_client, {"keys": {old: None}})
        assert answer.status_code == 200, answer.json()
        assert "budget_warning" not in answer.json()["result"]
        assert _budgets(organization)["keys"] == {"live-key": {"limit": 20}}

    def test_the_read_says_that_no_key_matches(self, auth_client, organization, old):
        read = auth_client.get(GATEWAY + "config/").json()["result"]
        assert read["budget_key_matches"][old]["matched"] is False
        assert read["budget_key_matches"]["live-key"]["matched"] is True


@pytest.mark.django_db
class TestWhatASaveAddsOrChangesMustMatchAKey:
    def test_a_changed_old_entry_is_refused(self, auth_client, organization, old):
        before = _budgets(organization)
        keys = {**before["keys"], old: {"limit": 11}}
        for answer in (
            _patch(auth_client, {"keys": {old: {"limit": 11}}}),
            _set(auth_client, "keys", keys),
            _whole(auth_client, {**before, "keys": keys}),
        ):
            assert answer.status_code == 400
            assert old in str(answer.json())
        assert _budgets(organization) == before

    def test_a_new_one_is_refused_and_only_it_is_named(
        self, auth_client, organization, old
    ):
        before = _budgets(organization)
        keys = {**before["keys"], "nobody": {"limit": 5}}
        for answer in (
            _patch(auth_client, {"keys": {"nobody": {"limit": 5}}}),
            _set(auth_client, "keys", keys),
            _whole(auth_client, {**before, "keys": keys}),
        ):
            assert answer.status_code == 400
            assert "nobody" in str(answer.json())
            assert old not in str(answer.json())
        assert _budgets(organization) == before

    def test_with_nothing_stored_an_unknown_key_is_refused(
        self, auth_client, organization, key
    ):
        budgets = {"enabled": True, "keys": {"nobody": {"limit": 5}}}
        assert _patch(auth_client, budgets).status_code == 400
        assert _set(auth_client, "keys", budgets["keys"]).status_code == 400
        assert _whole(auth_client, budgets).status_code == 400

    def test_a_save_with_live_keys_only_says_nothing(
        self, auth_client, organization, key
    ):
        answer = _set(auth_client, "keys", {"live-key": {"limit": 5}})
        assert answer.status_code == 200, answer.json()
        assert "budget_warning" not in answer.json()["result"]
