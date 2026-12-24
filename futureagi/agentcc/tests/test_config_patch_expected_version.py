"""A config patch must not undo a change made after its page was opened."""

from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig

URL = "/agentcc/gateways/default/update-config/"
CHANGED = "These settings changed after you opened them, so your change was not saved."

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture(autouse=True)
def pushed():
    with patch("agentcc.views.gateway.push_org_config", return_value=True) as push:
        yield push


def _save(client, expected_version=None, **patch_body):
    if expected_version is not None:
        patch_body["expected_version"] = expected_version
    return client.post(URL, patch_body, format="json")


def _config(organization, version, *, active=False, **fields):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=version, is_active=active, **fields
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _denying(*tools):
    return {"enabled": True, "deny": list(tools)}


def test_a_section_changed_since_it_was_read_is_refused(
    auth_client, organization, pushed
):
    _config(organization, 1, active=True, tool_policy=_denying())
    first = _save(auth_client, 1, tool_policy={"deny": ["delete_row"]})
    assert first.status_code == 200, first.content
    pushed.reset_mock()

    second = _save(auth_client, 1, tool_policy={"deny": ["send_mail"]})

    assert second.status_code == 409, second.content
    assert CHANGED in second.content.decode()
    assert _active(organization).version == 2
    assert _active(organization).tool_policy == _denying("delete_row")
    pushed.assert_not_called()


def test_a_change_to_another_section_is_no_conflict(auth_client, organization):
    _config(organization, 1, active=True, tool_policy=_denying())
    assert _save(auth_client, 1, tool_policy={"deny": ["a"]}).status_code == 200

    response = _save(auth_client, 1, cost_tracking={"enabled": True})

    assert response.status_code == 200, response.content
    active = _active(organization)
    assert active.tool_policy == _denying("a")
    assert active.cost_tracking["enabled"] is True


def test_a_rollback_since_the_read_is_a_conflict(auth_client, organization):
    # Version 1 is active again, a lower number than the page read.
    _config(organization, 1, active=True, tool_policy=_denying("old"))
    _config(organization, 2, tool_policy=_denying("new"))

    response = _save(auth_client, 2, tool_policy={"deny": ["new", "more"]})

    assert response.status_code == 409, response.content
    assert _active(organization).tool_policy == _denying("old")


def test_a_version_that_is_gone_is_a_conflict(auth_client, organization):
    _config(organization, 3, active=True, tool_policy=_denying())

    response = _save(auth_client, 2, tool_policy={"deny": ["a"]})

    assert response.status_code == 409, response.content


def test_a_patch_without_a_version_still_saves(auth_client, organization):
    _config(organization, 1, active=True, tool_policy=_denying("a"))

    response = _save(auth_client, tool_policy={"deny": ["b"]})

    assert response.status_code == 200, response.content
    assert _active(organization).tool_policy == _denying("b")


def test_the_version_alone_is_not_a_patch(auth_client, organization):
    _config(organization, 1, active=True)

    assert _save(auth_client, 1).status_code == 400


def test_turning_daily_caps_off_keeps_the_other_sections(auth_client, organization):
    # The body the console sends for "Turn off daily caps".
    _config(
        organization,
        4,
        active=True,
        budgets={
            "enabled": True,
            "admission_caps_enabled": True,
            "fail_mode": "closed",
            "no_max_tokens": "clamp",
            "org_limit": 100,
            "key_ids": {"key_a1": {"limit": 2, "period": "daily"}},
        },
        routing={"strategy": "round-robin", "agents": {"max_run_usd": 3}},
        tool_policy=_denying("delete_row"),
        cache={"enabled": True},
    )

    response = _save(
        auth_client,
        4,
        budgets={"admission_caps_enabled": False},
        routing={"agents": {"max_run_usd": None}},
        change_description="Deactivate admission caps",
    )

    assert response.status_code == 200, response.content
    active = _active(organization)
    assert active.budgets["admission_caps_enabled"] is False
    assert active.budgets["org_limit"] == 100
    assert "max_run_usd" not in active.routing["agents"]
    assert active.routing["strategy"] == "round-robin"
    assert active.tool_policy == _denying("delete_row")
    assert active.cache == {"enabled": True}
