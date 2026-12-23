"""The managed-tools switch and the other config writes: none loses the switch,
turns managed tools on by itself, or blocks the org's config."""

import secrets
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection, connections, transaction
from rest_framework.test import APIClient

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import config_push, connector_virtual_bundles
from agentcc.services.config_push import OrgConfigRejected, clear_last_bulk_sync
from agentcc.services.guardrail_sync import push_active_org_config
from agentcc.services.org_config_writer import lock_org, write_config_version
from agentcc.tests.test_org_payload_limit_concurrency import (
    _wait_for_blocked_peer_or_done,
    _worker_client,
)
from agentcc.views import guardrail_policy
from agentcc.views.connector_catalog import _persist_org_mcp_server

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SETTINGS_URL = "/agentcc/managed-tools/settings/"
ORG_CONFIGS_URL = "/agentcc/org-configs/"
UPDATE_CONFIG_URL = "/agentcc/gateways/default/update-config/"
POLICY_SYNC_URL = "/agentcc/guardrail-policies/sync/"
ADMIN_TOKEN = secrets.token_hex(32)
OTHER_WORKSPACE = "7f1d6c1e-3c1b-4a55-9d0b-2f6f0e8f7a11"
OFF = {"managed": {"enabled": False}}


@pytest.fixture(autouse=True)
def gateway():
    """The gateway client every push goes through."""
    client = MagicMock()
    with patch.object(config_push, "get_gateway_client", return_value=client):
        yield client


def _stored(organization, **sections):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, **sections
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _put(client, workspace, **change):
    return client.put(f"{SETTINGS_URL}?workspace={workspace.pk}", change, format="json")


def _served(organization):
    """What the gateway's bulk sync gets for the org, or None when left out."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    clear_last_bulk_sync()
    try:
        with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
            response = client.get("/agentcc/org-configs/bulk/")
    finally:
        clear_last_bulk_sync()
    assert response.status_code == 200, response.content
    return response.json()["result"].get(str(organization.id))


class TestSwitchSavedInTheOldPlace:
    """Stored versions can hold the switch as tool_policy.managed."""

    @pytest.fixture(autouse=True)
    def old_config(self, organization):
        return _stored(
            organization,
            tool_policy={
                "default_action": "allow",
                "managed": {"enabled": False, "workspaces": {OTHER_WORKSPACE: True}},
            },
        )

    def test_a_new_full_config_keeps_it(self, auth_client, organization, old_config):
        response = auth_client.post(
            ORG_CONFIGS_URL, {"tool_policy": {"default_action": "deny"}}, format="json"
        )

        assert response.status_code == 200, response.content
        active = _active(organization)
        assert (active.version, active.tool_policy) == (2, {"default_action": "deny"})
        assert active.tools == {"managed": old_config.tool_policy["managed"]}
        assert _served(organization)["tools"] == active.tools

    @pytest.mark.parametrize("tools", [{}, {"managed": None}])
    def test_the_org_is_synced_with_it(self, organization, old_config, tools):
        AgentccOrgConfig.no_workspace_objects.filter(pk=old_config.pk).update(
            tools=tools
        )

        served = _served(organization)

        assert served["tool_policy"] == {"default_action": "allow"}
        assert served["tools"] == {"managed": old_config.tool_policy["managed"]}

    def test_other_settings_can_be_saved(self, organization, old_config, user):
        write_config_version(organization, {"cache": {"enabled": False}}, user=user)

        assert _active(organization).version == 2
        assert _served(organization)["tools"] == {
            "managed": old_config.tool_policy["managed"]
        }


@pytest.mark.django_db(transaction=True)
def test_the_switch_is_pushed_and_synced_where_the_gateway_reads_it(
    auth_client, organization, workspace, gateway
):
    policy = {"default_action": "allow", "deny": ["shell"]}
    _stored(organization, tool_policy=policy, tools={"policy": {"zdr_required": True}})

    response = _put(auth_client, workspace, enabled=False, workspace_override=True)

    assert response.status_code == 200, response.content
    switch = {"enabled": False, "workspaces": {str(workspace.pk): True}}
    pushed = gateway.set_org_config.call_args.args[1]
    for sent in (pushed, _served(organization)):
        assert sent["tools"]["managed"] == switch
        assert sent["tools"]["policy"]["zdr_required"] is True
        assert sent["tool_policy"] == policy


def test_with_the_switch_in_both_places_the_gateway_place_is_used(
    auth_client, organization, workspace
):
    _stored(organization, tool_policy={"managed": {"enabled": True}}, tools=OFF)

    assert _served(organization)["tools"] == OFF
    settings = auth_client.get(f"{SETTINGS_URL}?workspace={workspace.pk}").json()
    assert settings["enabled"] is False

    response = auth_client.post(ORG_CONFIGS_URL, {}, format="json")

    assert response.status_code == 200, response.content
    active = _active(organization)
    assert (active.tool_policy, active.tools) == ({}, OFF)


def test_a_change_the_gateway_cannot_accept_is_refused(
    auth_client, organization, workspace
):
    stored = _stored(organization, tool_policy={"unknown_key": 1})

    response = _put(auth_client, workspace, enabled=False)

    assert response.status_code == 400, response.content
    assert "tool_policy.unknown_key" in response.content.decode()
    assert _active(organization).pk == stored.pk


@pytest.mark.parametrize(
    ("sections", "field"),
    [
        ({"tools": {"policy": {"unknown_key": 1}}}, "tools.policy.unknown_key"),
        ({"tools": {"managed": {"enabled": "maybe"}}}, "tools.managed.enabled"),
        ({"tool_policy": {"managed": {"unknown_key": 1}}}, "tools.managed.unknown_key"),
        ({"tool_policy": {"managed": "off"}}, "tools.managed"),
        ({"tools": ["search"]}, "tools"),
        ({"tools": []}, "tools"),
        ({"tools": "off"}, "tools"),
        ({"tools": 0}, "tools"),
    ],
)
def test_a_stored_tools_section_the_gateway_refuses_does_not_block_the_org(
    sections, field, organization, user
):
    _stored(organization, routing={"strategy": "round_robin"}, **sections)

    with patch.object(config_push.logger, "warning") as warning:
        served = _served(organization)

    warning.assert_any_call(
        "tools_section_refused", org_id=str(organization.id), fields=[field]
    )
    assert served["routing"]["strategy"] == "round_robin"
    # Left out, it would turn managed tools on: the gateway's default is on.
    assert served["tools"] == OFF
    with pytest.raises(OrgConfigRejected, match=field):
        write_config_version(organization, {"cache": {"enabled": False}}, user=user)


def test_an_empty_switch_does_not_hide_the_old_one(
    auth_client, organization, workspace
):
    _stored(organization, tools={"managed": None}, tool_policy=OFF)

    response = auth_client.get(f"{SETTINGS_URL}?workspace={workspace.pk}")

    assert response.status_code == 200, response.content
    assert response.json()["org_enabled"] is False
    assert _served(organization)["tools"] == OFF


@pytest.mark.parametrize(
    "sections",
    [
        {"tools": ["managed"]},
        {"tools": {"managed": "off"}},
        {"tool_policy": {"managed": "off"}},
    ],
)
def test_clearing_an_override_does_not_turn_on_a_switch_the_gateway_refuses(
    auth_client, organization, workspace, sections
):
    _stored(organization, **sections)
    assert _served(organization)["tools"] == OFF

    response = _put(auth_client, workspace, workspace_override=None)

    assert response.status_code == 200, response.content
    assert _served(organization)["tools"] == OFF


def _save_beside_the_switch(organization, workspace, user, run):
    """Call ``run(start)`` and save the switch in another connection when it
    calls ``start``, which returns once that save waits for a lock."""
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL locks")
    client = _worker_client(user, workspace)
    saves, waited = [], []

    def save_switch():
        try:
            return _put(client, workspace, enabled=False)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def start():
            saves.append(pool.submit(save_switch))
            waited.append(_wait_for_blocked_peer_or_done(saves[0]))

        run(start)
        saved = saves[0].result(timeout=30)
    assert waited == [True]
    assert saved.status_code == 200, saved.content


def _then(start, call):
    """``call``, with the switch saved beside it once it returned."""

    def called(*args, **kwargs):
        result = call(*args, **kwargs)
        start()
        return result

    return called


@pytest.mark.django_db(transaction=True)
class TestSwitchSavedBesideAnotherSave:
    """Each other save has made its change and not committed yet."""

    @pytest.fixture(autouse=True)
    def config(self, organization):
        return _stored(organization)

    def test_update_config(self, auth_client, organization, workspace, user):
        def update_config(start):
            check = _then(start, config_push.validate_org_config)
            with patch("agentcc.views.gateway.validate_org_config", check):
                response = auth_client.post(
                    UPDATE_CONFIG_URL,
                    {"rate_limiting": {"enabled": True}},
                    format="json",
                )
            assert response.status_code == 200, response.content

        _save_beside_the_switch(organization, workspace, user, update_config)

        active = _active(organization)
        assert (active.version, active.tools) == (3, OFF)
        assert active.rate_limiting == {"enabled": True}

    def test_connector(self, organization, workspace, user):
        def connect(start):
            check = _then(start, config_push.validate_org_config)
            with patch("agentcc.views.connector_catalog.validate_org_config", check):
                _persist_org_mcp_server(
                    organization,
                    server_id="docs",
                    server_entry={"url": "https://mcp.example.com/mcp"},
                    actor=user,
                    change_description="connect",
                )

        _save_beside_the_switch(organization, workspace, user, connect)

        active = _active(organization)
        assert (active.version, active.tools) == (3, OFF)
        assert "docs" in active.mcp["servers"]

    def test_virtual_bundle(self, organization, workspace, user, config):
        config.mcp = {"servers": {"docs": {"url": "https://mcp.example.com/mcp"}}}
        config.save()

        def bundle(start):
            check = _then(start, config_push.validate_org_config)
            with patch.object(connector_virtual_bundles, "validate_org_config", check):
                connector_virtual_bundles.save_virtual_bundle(
                    organization, slug="ops-bundle", connectors=["docs"], actor=user
                )

        _save_beside_the_switch(organization, workspace, user, bundle)

        active = _active(organization)
        assert (active.version, active.tools) == (3, OFF)
        assert "ops-bundle" in active.mcp["virtual_servers"]

    def test_a_writer_that_locks_only_the_organization_row(
        self, organization, workspace, user
    ):
        def write(start):
            write_config_version(
                organization,
                {"rate_limiting": {"enabled": True}},
                prepare=lambda config: start(),
                user=user,
            )

        _save_beside_the_switch(organization, workspace, user, write)

        active = _active(organization)
        assert (active.version, active.tools) == (3, OFF)
        assert active.rate_limiting == {"enabled": True}

    def test_a_writer_that_locks_the_organization_row_then_the_payload(
        self, organization, workspace, user
    ):
        def lock_both(start):
            with transaction.atomic():
                lock_org(organization.pk)
                start()
                config_push.lock_org_payload(organization.pk)

        _save_beside_the_switch(organization, workspace, user, lock_both)

        assert _active(organization).tools == OFF

    def test_guardrail_policy_sync(self, auth_client, organization, workspace, user):
        def sync(start):
            prepare = _then(start, guardrail_policy.prepare_global_policy_eval_ids)
            with patch.object(
                guardrail_policy, "prepare_global_policy_eval_ids", prepare
            ):
                response = auth_client.post(POLICY_SYNC_URL, {}, format="json")
            assert response.status_code == 200, response.content

        _save_beside_the_switch(organization, workspace, user, sync)

        assert _active(organization).tools == OFF


@pytest.mark.django_db(transaction=True)
def test_a_policy_sync_beside_a_config_push(auth_client, organization):
    """A push takes the config writer lock and then the row, so the sync must too."""
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL locks")
    _stored(organization)
    pushes, waited = [], []

    def push():
        try:
            return push_active_org_config(organization, lambda org_id, config: True)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def start():
            pushes.append(pool.submit(push))
            waited.append(_wait_for_blocked_peer_or_done(pushes[0]))

        prepare = _then(start, guardrail_policy.prepare_global_policy_eval_ids)
        with patch.object(guardrail_policy, "prepare_global_policy_eval_ids", prepare):
            response = auth_client.post(POLICY_SYNC_URL, {}, format="json")
        pushed, _ = pushes[0].result(timeout=30)

    assert waited == [True]
    assert response.status_code == 200, response.content
    assert response.json()["result"]["gateway_synced"] is True
    assert pushed is True
